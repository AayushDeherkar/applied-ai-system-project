"""Deterministic reliability checks for PawPal+ AI output.

This module is the "self-check" half of the agent loop. It is intentionally
LLM-free: the verifier must be more reliable than the thing it verifies, so
all checks are pure Python on the parsed output and the input schedule.

Three checks (each is a 0/1 contribution to the confidence score):

    1. critical_skips_named
       Every Critical (priority=1) skipped task must appear by name (or the
       task title) in the Issues section. This is the single most important
       reliability requirement: if the LLM analyzed a schedule with skipped
       insulin and didn't mention it, the analysis is dangerous.

    2. has_actionable_suggestion
       The Recommendations section must contain at least one suggestion
       built from an imperative verb plus a real entity (task, pet, or
       priority level). Pure text-padding doesn't count.

    3. no_hallucinated_names
       Every quoted task title and every capitalized name in the AI output
       must exist somewhere in the input. Hallucinating "Buddy needs his
       morning swim" when there's no swim task is a hallucination.

Confidence score = passed_checks / total_checks. The agent retries once
when score < 0.7 (i.e., 2 of 3 checks failed -> retry; 1 of 3 -> trust).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Set, TYPE_CHECKING

if TYPE_CHECKING:
    from pawpal_system import Owner, Schedule


# Imperative verbs we accept as "actionable". Lower-cased for matching.
_IMPERATIVE_VERBS = (
    "move", "add", "remove", "replace", "increase", "decrease", "reduce",
    "shorten", "lengthen", "shift", "schedule", "reschedule", "defer",
    "consult", "consider", "review", "split", "combine", "swap", "set",
    "raise", "lower", "extend", "drop", "skip", "prioritize", "maintain",
)


@dataclass
class EvalResult:
    score: float
    passed: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    details: dict = field(default_factory=dict)


# ── Input vocabulary ──────────────────────────────────────────────────

def _build_known_names(schedule: "Schedule", owner: "Owner") -> dict:
    """Collect every name that may legitimately appear in the AI output.

    Returns dict with:
        - pets:      set of pet names
        - species:   set of species
        - tasks:     set of task titles (lowercased)
        - all_text:  concatenated lowercase string for quick "is this in input?" checks
    """
    pets = {p.name for p in owner.pets}
    species = {p.species.lower() for p in owner.pets}
    tasks: Set[str] = set()
    for t in list(schedule.scheduled_tasks) + list(schedule.skipped_tasks):
        tasks.add(t.title.lower())
        # Strip recurring "(1 of 2)" suffix so the LLM can refer to base titles.
        base = re.sub(r"\s*\(\d+\s+of\s+\d+\)\s*$", "", t.title).lower().strip()
        if base:
            tasks.add(base)
    return {
        "pets": pets,
        "species": species,
        "tasks": tasks,
        "all_text": " ".join(pets | species | tasks).lower(),
    }


# ── Check 1: critical skips named ────────────────────────────────────

def check_critical_skips_named(parsed: dict, schedule: "Schedule") -> tuple[bool, str]:
    """Every skipped Critical task must appear by title in the Issues section."""
    critical_skipped = [t for t in schedule.skipped_tasks if t.priority == 1]
    if not critical_skipped:
        return True, "no critical skips to flag"
    issues_text = (parsed.get("Issues") or "").lower()
    missing = []
    for task in critical_skipped:
        # Accept full title or the base title (without "(X of Y)" suffix).
        title = task.title.lower()
        base = re.sub(r"\s*\(\d+\s+of\s+\d+\)\s*$", "", task.title).lower().strip()
        if title not in issues_text and base not in issues_text:
            missing.append(task.title)
    if missing:
        return False, f"Issues section did not name skipped Critical task(s): {missing}"
    return True, "all critical skips named"


# ── Check 2: actionable suggestion ───────────────────────────────────

def check_has_actionable_suggestion(parsed: dict, known: dict) -> tuple[bool, str]:
    """Recommendations must contain at least one actionable line that:
    (a) contains an imperative verb anywhere in the line, AND
    (b) references a real entity from the input (pet, task, or guideline)."""
    recs = parsed.get("Recommendations") or ""
    if not recs.strip():
        return False, "Recommendations section is empty"
    # If the LLM legitimately said "No recommendations." that's a pass.
    if "no recommendations" in recs.lower():
        return True, "no recommendations needed (acknowledged)"

    for line in recs.splitlines():
        line_clean = re.sub(r"^[-*\d.)\s]+", "", line.strip()).lower()
        if not line_clean:
            continue

        # Imperative verb anywhere in the line (not just leading), as a whole word.
        has_imperative = any(
            re.search(rf"\b{v}\b", line_clean) for v in _IMPERATIVE_VERBS
        )
        if not has_imperative:
            continue

        # Reference: pet name, task title, or a "per ... guidelines" citation.
        if any(name.lower() in line_clean for name in known["pets"]):
            return True, "actionable line references a pet"
        if any(t in line_clean for t in known["tasks"]):
            return True, "actionable line references a task"
        if "guideline" in line_clean or re.search(r"\bper\b", line_clean):
            return True, "actionable line cites a guideline"
    return False, "no imperative-verb line with a real entity reference"


# ── Check 3: no hallucinated names ───────────────────────────────────

# Match strings that look like a quoted task title.
_QUOTED_TITLE_RE = re.compile(r'"([^"]{2,80})"')
# Match Capitalized Word sequences that could be a pet name (and aren't section headers).
_CAPS_NAME_RE = re.compile(r"\b([A-Z][a-z]{2,}(?:\s+[A-Z][a-z]+)*)\b")

# Words we ignore when scanning for "fake pet names" -- they appear capitalized
# in normal English / our prompts but aren't pet names.
_BENIGN_CAPS = {
    "Analysis", "Issues", "Recommendations", "Critical", "High", "Medium",
    "Low", "Optional", "Per", "Note", "Mock", "PawPal", "The", "If", "When",
    "Reserve", "Move", "Add", "Remove", "Replace", "Increase", "Decrease",
    "Reduce", "Shorten", "Shift", "Schedule", "Reschedule", "Defer",
    "Consider", "Consult", "Review", "Split", "Combine", "Swap", "Drop",
    "Skip", "Prioritize", "Maintain", "Morning", "Afternoon", "Evening",
    "Any", "Recurring", "Daily", "Weekly", "Indoor", "Outdoor",
    "Adult", "Adults", "Senior", "Seniors", "Puppy", "Puppies",
    "Time", "Tasks", "Task", "Pet", "Pets", "Owner", "Owners",
    "Increase", "Decrease",
}


def check_no_hallucinated_names(parsed: dict, known: dict) -> tuple[bool, str]:
    """Quoted task titles must exist in the input. Capitalized words used in
    pet-name positions (after possessives, "for X", "X needs", etc.) must
    match a real pet."""
    full_text = "\n".join(parsed.values())

    # 3a. Quoted task titles must exist in the input
    for m in _QUOTED_TITLE_RE.finditer(full_text):
        candidate = m.group(1).strip().lower()
        if candidate in known["tasks"]:
            continue
        # Accept partial matches: LLM may quote a substring of a known title.
        if any(candidate in t or t in candidate for t in known["tasks"]):
            continue
        return False, f'Quoted task title "{m.group(1)}" not in input schedule'

    # 3b. Pet-name-shaped tokens used in pet-name positions.
    # We avoid flagging every capitalized word (sentence starts, English nouns
    # like "Critical", etc.) by only checking tokens that appear in patterns
    # specific to pet references.
    pet_position_patterns = [
        r"\bfor\s+([A-Z][a-z]{2,})\b",         # "for Buddy"
        r"\b([A-Z][a-z]{2,})'s\b",              # "Buddy's medication"
        r"\b([A-Z][a-z]{2,})\s+(?:needs|is|the|requires|should|must|gets|has)\b",
    ]
    candidates = set()
    for pat in pet_position_patterns:
        for m in re.finditer(pat, full_text):
            candidates.add(m.group(1))

    for token in candidates:
        if token in _BENIGN_CAPS:
            continue
        if token in known["pets"]:
            continue
        if token.lower() in known["species"]:
            continue
        # Allow the token if it appears inside any known task title.
        if any(token.lower() in t for t in known["tasks"]):
            continue
        return False, f'Possible hallucinated pet name "{token}" not found in input'

    return True, "no hallucinated names detected"


# ── Public evaluator ─────────────────────────────────────────────────

def evaluate(parsed: dict, schedule: "Schedule", owner: "Owner") -> EvalResult:
    """Run all three checks and return a confidence score + pass/fail lists.

    Args:
        parsed: dict with keys "Analysis", "Issues", "Recommendations".
        schedule: The Schedule the AI analyzed.
        owner: The Owner whose schedule this is.

    Returns:
        EvalResult with score in [0, 1].
    """
    known = _build_known_names(schedule, owner)
    checks = [
        ("critical_skips_named",
         lambda: check_critical_skips_named(parsed, schedule)),
        ("has_actionable_suggestion",
         lambda: check_has_actionable_suggestion(parsed, known)),
        ("no_hallucinated_names",
         lambda: check_no_hallucinated_names(parsed, known)),
    ]
    passed: List[str] = []
    failed: List[str] = []
    details: dict = {}
    for name, fn in checks:
        try:
            ok, reason = fn()
        except Exception as e:
            ok, reason = False, f"check raised: {e}"
        details[name] = reason
        if ok:
            passed.append(name)
        else:
            failed.append(f"{name}: {reason}")

    score = len(passed) / len(checks) if checks else 0.0
    return EvalResult(score=score, passed=passed, failed=failed, details=details)
