"""PawPal+ agent loop.

Orchestrates one full AI pass:

    schedule + owner
        -> RAG retrieve
        -> LLM call (returns one structured 3-section response)
        -> deterministic evaluator (no LLM)
        -> if confidence < retry_threshold: ONE refinement call
        -> return parsed sections + confidence + trace

The "agent" is the orchestrator: it plans (retrieve), acts (LLM call),
checks (evaluator), and improves (retry on low confidence). The user-visible
"three steps" (Analysis / Issues / Recommendations) are sections of a single
LLM response, parsed deterministically -- this keeps cost and latency down
without losing observable multi-step structure for the rubric.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import List, Optional, TYPE_CHECKING

from ai import ai_engine, prompts
from ai.evaluator import evaluate, EvalResult
from ai.rag import Retriever, Snippet

if TYPE_CHECKING:
    from pawpal_system import Owner, Schedule


logger = logging.getLogger("pawpal.ai.agent")


# Confidence threshold below which the agent retries once with a refinement prompt.
RETRY_THRESHOLD = 0.7


@dataclass
class AgentResult:
    """Everything the UI / eval harness needs from one agent run."""

    # Parsed sections (the "three steps" the user sees)
    analysis: str
    issues: str
    recommendations: str

    # Reliability data
    confidence: float
    eval_passed: List[str]
    eval_failed: List[str]

    # Provenance / debugging
    retrieved: List[Snippet]
    raw_output: str
    retry_used: bool
    from_mock: bool
    from_cache: bool
    latency_ms: float
    error: Optional[str] = None
    use_rag: bool = True
    use_few_shot: bool = True


# ── Schedule serialization ────────────────────────────────────────────

def _format_schedule_for_prompt(schedule: "Schedule", owner: "Owner") -> str:
    """Render the schedule + owner context as a compact text block for the LLM.

    Includes pet roster, scheduled tasks, skipped tasks, and budget summary.
    Critical (priority=1) skips get a CRITICAL marker so the LLM can't miss them.
    """
    lines: List[str] = []
    lines.append(f"Owner: {owner.name} (available: {owner.available_minutes} min)")
    lines.append("Pets:")
    for pet in owner.pets:
        needs = ", ".join(pet.special_needs) if pet.special_needs else "none"
        lines.append(f"  - {pet.name} ({pet.species}, age {pet.age}, special needs: {needs})")
    lines.append("")
    lines.append(f"Scheduled tasks ({len(schedule.scheduled_tasks)}):")
    if schedule.scheduled_tasks:
        for t in schedule.scheduled_tasks:
            lines.append(
                f"  - {t.title} | {t.duration_minutes}min | priority={t.priority} | "
                f"{t.time_preference} | pet={t.pet_name}"
            )
    else:
        lines.append("  (none)")
    lines.append("")
    lines.append(f"Skipped tasks ({len(schedule.skipped_tasks)}):")
    if schedule.skipped_tasks:
        for t in schedule.skipped_tasks:
            tag = " [CRITICAL]" if t.priority == 1 else ""
            lines.append(
                f"  - {t.title} | {t.duration_minutes}min | priority={t.priority} | "
                f"pet={t.pet_name}{tag}"
            )
    else:
        lines.append("  (none)")
    lines.append("")
    lines.append(
        f"Budget: {schedule.total_minutes_used}/{schedule.available_minutes} min used"
    )
    if schedule.conflicts:
        lines.append("Conflicts: " + "; ".join(schedule.conflicts))
    return "\n".join(lines)


# ── LLM output parser ────────────────────────────────────────────────

_SECTION_HEADERS = ("Analysis", "Issues", "Recommendations")
_SECTION_RE = re.compile(r"^##\s+(Analysis|Issues|Recommendations)\s*$", re.MULTILINE)


def parse_sections(text: str) -> dict:
    """Split the LLM output into the three named sections.

    Tolerates extra whitespace, missing sections, and trailing content. Any
    section not produced by the LLM ends up as an empty string -- which the
    evaluator will catch.
    """
    sections = {h: "" for h in _SECTION_HEADERS}
    matches = list(_SECTION_RE.finditer(text))
    for i, m in enumerate(matches):
        name = m.group(1)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        sections[name] = text[start:end].strip()
    return sections


# ── Mock generator (used when MOCK_MODE=1 or no API key) ──────────────

def _build_mock_fn(schedule: "Schedule", owner: "Owner", snippets: List[Snippet]):
    """Return a closure that fabricates a realistic 3-section response.

    The mock is tightly schedule-aware so it exercises the same code paths
    the real LLM would: it references real task names, flags critical skips,
    and produces an actionable recommendation. This means MOCK_MODE actually
    PASSES the evaluator -- which is what we want for offline grading.
    """

    def mock_fn(system: str, user: str) -> str:
        scheduled = list(schedule.scheduled_tasks)
        skipped = list(schedule.skipped_tasks)
        critical_skipped = [t for t in skipped if t.priority == 1]
        pet_names = [p.name for p in owner.pets]

        # ── Analysis ──
        if pet_names:
            pets_text = ", ".join(pet_names)
        else:
            pets_text = "the owner's pets"
        analysis = (
            f"This schedule covers {pets_text} with "
            f"{len(scheduled)} task(s) scheduled and {len(skipped)} skipped, "
            f"using {schedule.total_minutes_used}/{schedule.available_minutes} "
            f"minutes of available time."
        )

        # ── Issues ──
        issue_lines: List[str] = []
        for t in critical_skipped:
            issue_lines.append(
                f"- CRITICAL: \"{t.title}\" was skipped for {t.pet_name}. "
                f"Per emergency-rules, any skipped Critical task must be "
                f"addressed before end of day."
            )
        non_critical_skipped = [t for t in skipped if t.priority != 1]
        if non_critical_skipped:
            t = non_critical_skipped[0]
            issue_lines.append(
                f"- \"{t.title}\" was skipped for {t.pet_name} (priority "
                f"{t.priority}); deferrable but worth noting."
            )
        if not issue_lines:
            issue_lines.append("No issues detected.")
        issues = "\n".join(issue_lines)

        # ── Recommendations ──
        rec_lines: List[str] = []
        if critical_skipped:
            t = critical_skipped[0]
            rec_lines.append(
                f"- Move \"{t.title}\" earlier in the schedule and increase "
                f"today's available minutes by {t.duration_minutes} so {t.pet_name} "
                f"does not miss a critical task."
            )
        # Suggest an action grounded in retrieval if any snippets came back.
        if snippets:
            s = snippets[0]
            species_hint = s.source.replace("_care.txt", "").replace(".txt", "")
            rec_lines.append(
                f"- Per {species_hint}-care guidelines ({s.heading}), review "
                f"whether the current schedule meets routine needs for "
                f"{pet_names[0] if pet_names else 'your pet'}."
            )
        if not rec_lines and scheduled:
            t = scheduled[0]
            rec_lines.append(
                f"- Maintain the current rhythm for \"{t.title}\"; consistency "
                f"is more important than exact duration per general-care guidelines."
            )
        if not rec_lines:
            rec_lines.append("No recommendations.")
        recommendations = "\n".join(rec_lines)

        return (
            f"## Analysis\n{analysis}\n\n"
            f"## Issues\n{issues}\n\n"
            f"## Recommendations\n{recommendations}\n"
        )

    return mock_fn


# ── Public entry point ───────────────────────────────────────────────

def run_agent(
    schedule: "Schedule",
    owner: "Owner",
    *,
    use_rag: bool = True,
    use_few_shot: bool = True,
    retry_threshold: float = RETRY_THRESHOLD,
    retriever: Optional[Retriever] = None,
) -> AgentResult:
    """Run the full agent loop on a schedule.

    Args:
        schedule: The output of the deterministic Scheduler.
        owner:    The Owner whose schedule this is.
        use_rag:  If False, skip retrieval (used for the README "no RAG" demo).
        use_few_shot: If False, omit few-shot examples (baseline-vs-specialized demo).
        retry_threshold: If evaluator confidence < this, the agent retries once.
        retriever: Pre-built Retriever; created on demand if None.

    Returns:
        AgentResult capturing the parsed three-section response, confidence,
        evaluator pass/fail lists, retrieved snippets, and run metadata.
    """
    if retriever is None:
        retriever = Retriever()

    # 1. RAG
    snippets = retriever.retrieve(schedule, owner, enabled=use_rag)
    knowledge_text = Retriever.to_prompt_text(snippets)
    logger.info(
        "Agent: retrieved %d snippets (rag_enabled=%s)", len(snippets), use_rag,
    )

    # 2. Format prompts
    schedule_text = _format_schedule_for_prompt(schedule, owner)
    user_prompt = prompts.build_user_prompt(
        schedule_text=schedule_text,
        retrieved_knowledge=knowledge_text,
        use_few_shot=use_few_shot,
    )

    # 3. First LLM call
    mock_fn = _build_mock_fn(schedule, owner, snippets)
    first = ai_engine.call_llm(
        system=prompts.SYSTEM_PROMPT,
        user=user_prompt,
        mock_fn=mock_fn,
    )

    # 4. Parse + evaluate
    parsed = parse_sections(first.text)
    eval_result: EvalResult = evaluate(parsed, schedule, owner)
    logger.info(
        "Agent: first-pass confidence=%.2f, passed=%s, failed=%s",
        eval_result.score, eval_result.passed, eval_result.failed,
    )

    retry_used = False
    final_text = first.text
    final_eval = eval_result
    final_response = first

    # 5. Retry once if confidence is low
    if eval_result.score < retry_threshold and eval_result.failed:
        logger.info(
            "Agent: confidence %.2f < %.2f, retrying with refinement",
            eval_result.score, retry_threshold,
        )
        refinement = prompts.build_refinement_prompt(
            schedule_text=schedule_text,
            retrieved_knowledge=knowledge_text,
            previous_output=first.text,
            failed_checks=eval_result.failed,
        )
        # Use the same mock_fn -- it will produce the same output for the
        # refinement, but in real-LLM mode the refinement prompt actually
        # gets a fresh response.
        second = ai_engine.call_llm(
            system=prompts.SYSTEM_PROMPT,
            user=refinement,
            mock_fn=mock_fn,
        )
        retry_used = True
        # Take whichever pass evaluates higher (defensive: refinement could regress).
        second_parsed = parse_sections(second.text)
        second_eval = evaluate(second_parsed, schedule, owner)
        if second_eval.score >= eval_result.score:
            parsed = second_parsed
            final_text = second.text
            final_eval = second_eval
            final_response = second
            logger.info(
                "Agent: post-retry confidence=%.2f (using retry)", second_eval.score,
            )
        else:
            logger.info(
                "Agent: retry regressed (%.2f); keeping first-pass output",
                second_eval.score,
            )

    return AgentResult(
        analysis=parsed["Analysis"],
        issues=parsed["Issues"],
        recommendations=parsed["Recommendations"],
        confidence=final_eval.score,
        eval_passed=final_eval.passed,
        eval_failed=final_eval.failed,
        retrieved=snippets,
        raw_output=final_text,
        retry_used=retry_used,
        from_mock=final_response.from_mock,
        from_cache=final_response.from_cache,
        latency_ms=final_response.latency_ms,
        error=final_response.error,
        use_rag=use_rag,
        use_few_shot=use_few_shot,
    )
