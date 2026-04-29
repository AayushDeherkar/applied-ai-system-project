"""Prompt templates for the PawPal+ AI layer.

Centralizes the system prompt and few-shot examples so we can:
1. Diff against a "no-examples" baseline to demonstrate specialization (rubric stretch).
2. Keep the LLM output in a fixed, parseable structure (3 labeled sections).
"""

# ── System prompt ─────────────────────────────────────────────────────
#
# The model is told to:
#   - Reason as a pet care analyst (not a vet)
#   - Use ONLY task/pet names that appear in the input (anti-hallucination)
#   - Output exactly three sections with fixed headers, in order
#
# Fixed headers let agent.py split the output deterministically and let
# evaluator.py check that all three sections exist.

SYSTEM_PROMPT = """You are PawPal+, a pet-care planning analyst.

Your job is to review a daily care schedule and the retrieved knowledge
snippets, then produce a focused analysis the owner can act on.

STRICT OUTPUT FORMAT (three sections, in this exact order, with these exact headers):

## Analysis
A short, factual summary of the schedule. Mention how many tasks were scheduled,
how many were skipped, and which pets are covered. 2-4 sentences.

## Issues
List concrete problems. Each issue must reference a real task or pet name from
the input. Critical (priority 1) tasks that were skipped MUST appear here and be
flagged as critical. If there are no issues, write "No issues detected."

## Recommendations
List 2-4 specific, actionable suggestions. Each suggestion must reference a real
pet, task, or care principle from the retrieved knowledge. Use imperative verbs
("Move...", "Add...", "Replace..."). If you have no suggestions, write
"No recommendations."

RULES:
- NEVER invent task names, pet names, or species that are not in the input.
- NEVER provide veterinary medical advice; suggest consulting a vet for medical questions.
- Cite retrieved knowledge by topic (e.g., "per dog-care guidelines") when used.
- Keep the total response under 250 words.
"""


# ── Few-shot examples ─────────────────────────────────────────────────
#
# Three carefully-chosen examples that teach the model:
#   1. How to flag a critical skipped task (heartworm meds)
#   2. How to handle a fine schedule (don't manufacture problems)
#   3. How to flag over-budget time without inventing facts

FEW_SHOT_EXAMPLES = """Here are examples of well-formed analyses.

EXAMPLE 1 — Critical task skipped:
Input schedule:
- Pet: Buddy (dog), age 5
- Scheduled: "Morning walk" (30min, High), "Feed breakfast" (10min, Critical)
- Skipped: "Heartworm medication" (5min, Critical) -- not enough time
- Time: 40/45 min used
Retrieved knowledge:
- dog_care: Heartworm medication is time-sensitive; missing a dose can be dangerous.
- emergency_rules: Skipped Critical (priority 1) tasks must be escalated.

## Analysis
Buddy's schedule covers a morning walk and breakfast (40/45 min used). One
critical task was skipped due to the time budget.

## Issues
- CRITICAL: "Heartworm medication" was skipped for Buddy. Per emergency-rules,
  any skipped Critical task must be addressed before end of day.

## Recommendations
- Move "Heartworm medication" earlier in the schedule; it only takes 5 minutes
  and is time-sensitive per dog-care guidelines.
- Increase today's available minutes by 5 to fit all Critical tasks for Buddy.

---

EXAMPLE 2 — Healthy schedule, nothing skipped:
Input schedule:
- Pet: Mochi (cat), age 3
- Scheduled: "Feed" (10min, Critical), "Litter clean" (10min, High), "Play" (15min, Medium)
- Skipped: none
- Time: 35/60 min used
Retrieved knowledge:
- cat_care: Indoor cats need daily play to prevent boredom and obesity.

## Analysis
Mochi's schedule has 3 tasks scheduled, 0 skipped, and uses 35 of 60 available
minutes. All priority levels are covered.

## Issues
No issues detected.

## Recommendations
- Consider adding a second short play session in the evening, since indoor cats
  benefit from twice-daily activity per cat-care guidelines.
- Reserve the unused 25 minutes for grooming or vet-visit prep.

---

EXAMPLE 3 — Over-budget multi-pet day:
Input schedule:
- Pets: Rex (dog), Luna (cat)
- Scheduled: "Walk Rex" (30min, High), "Feed Rex" (10min, Critical),
  "Feed Luna" (10min, Critical)
- Skipped: "Walk Rex (2 of 2)" (30min, High), "Grooming Luna" (20min, Low)
- Time: 50/50 min used
Retrieved knowledge:
- dog_care: Adult dogs typically need 2 walks per day for exercise and bathroom needs.
- general_care: When over-budget, prioritize Critical and High before Low/Optional.

## Analysis
Rex and Luna's schedule is fully booked at 50/50 min used. Two tasks were
skipped: a second walk for Rex and grooming for Luna.

## Issues
- Rex is missing his second daily walk. Per dog-care guidelines, adult dogs
  benefit from 2 walks per day.
- "Grooming Luna" was skipped; this is Low priority and acceptable to defer.

## Recommendations
- Add 30 minutes to today's budget so Rex can get his second walk, OR shorten
  the morning walk to 20 min and add an evening 20-min walk.
- Reschedule "Grooming Luna" to a day with more available time; it is Low
  priority per general-care guidelines.
"""


def build_user_prompt(schedule_text: str, retrieved_knowledge: str, use_few_shot: bool = True) -> str:
    """Build the user-side prompt sent to the LLM.

    Args:
        schedule_text: Human-readable schedule (from Schedule.get_explanation())
        retrieved_knowledge: Concatenated RAG snippets (from Retriever.retrieve())
        use_few_shot: If False, omit the few-shot examples (used for the
                      baseline-vs-specialized diff in the README).

    Returns:
        A single user-message string ready for the Anthropic API.
    """
    parts = []
    if use_few_shot:
        parts.append(FEW_SHOT_EXAMPLES)
        parts.append("---")
        parts.append("Now analyze the following real schedule.\n")
    parts.append("INPUT SCHEDULE:")
    parts.append(schedule_text)
    parts.append("")
    parts.append("RETRIEVED KNOWLEDGE:")
    parts.append(retrieved_knowledge if retrieved_knowledge.strip() else "(none)")
    parts.append("")
    parts.append("Produce your three-section analysis now.")
    return "\n".join(parts)


def build_refinement_prompt(
    schedule_text: str,
    retrieved_knowledge: str,
    previous_output: str,
    failed_checks: list,
) -> str:
    """Build a follow-up prompt asking the model to fix specific reliability failures.

    Used by the agent's retry loop when evaluator confidence < 0.7.
    """
    failures = "\n".join(f"- {c}" for c in failed_checks)
    return (
        "Your previous analysis failed these reliability checks:\n"
        f"{failures}\n\n"
        "Fix the issues and produce a corrected three-section analysis. "
        "Use ONLY task/pet names that appear in the input schedule.\n\n"
        f"INPUT SCHEDULE:\n{schedule_text}\n\n"
        f"RETRIEVED KNOWLEDGE:\n{retrieved_knowledge}\n\n"
        f"YOUR PREVIOUS OUTPUT:\n{previous_output}\n\n"
        "Now produce the corrected analysis."
    )
