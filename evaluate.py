"""PawPal+ AI evaluation harness.

Runs the AI agent on a set of pre-defined scenarios and reports:
    - per-scenario pass/fail (deterministic checks + scenario-specific assertions)
    - overall accuracy (X/N)
    - average confidence

Run:
    python evaluate.py                # uses MOCK_MODE if no API key
    MOCK_MODE=1 python evaluate.py    # force mock (offline)

This is intentionally separate from `test_pawpal.py`, which covers the
deterministic scheduler. evaluate.py is the *AI layer's* test harness.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Callable, List

# Default to MOCK_MODE if no key; the harness should run offline by default.
if not os.environ.get("ANTHROPIC_API_KEY") and os.environ.get("MOCK_MODE") is None:
    os.environ["MOCK_MODE"] = "1"

from pawpal_system import Owner, Pet, Task, RecurringTask, Scheduler
from ai.agent import run_agent, AgentResult
from ai import ai_engine


# ── Scenario container ────────────────────────────────────────────────

@dataclass
class Scenario:
    name: str
    description: str
    build: Callable[[], tuple]                 # returns (schedule, owner)
    assertions: Callable[[AgentResult], List[str]]  # returns list of failure messages


# ── Scenario builders ─────────────────────────────────────────────────

def _scenario_healthy_single_dog():
    owner = Owner("Aayush", 90)
    buddy = Pet("Buddy", "dog", 3)
    buddy.add_task(Task("Morning walk", 25, 2, "morning"))
    buddy.add_task(Task("Feed breakfast", 10, 1, "morning"))
    buddy.add_task(Task("Evening walk", 25, 2, "evening"))
    buddy.add_task(Task("Feed dinner", 10, 1, "evening"))
    owner.add_pet(buddy)
    return Scheduler(owner, "priority").build_schedule(), owner


def _scenario_critical_medication_skipped():
    # Budget too tight to fit heartworm meds after the long walk
    owner = Owner("Aayush", 10)
    buddy = Pet("Buddy", "dog", 5)
    buddy.add_task(Task("Heartworm pill", 6, 1, "morning"))
    buddy.add_task(Task("Insulin shot", 6, 1, "morning"))
    owner.add_pet(buddy)
    return Scheduler(owner, "duration").build_schedule(), owner


def _scenario_over_budget_multi_pet():
    owner = Owner("Aayush", 30)
    rex = Pet("Rex", "dog", 4)
    rex.add_task(Task("Walk Rex", 30, 2, "morning"))
    rex.add_task(Task("Feed Rex", 10, 1, "morning"))
    luna = Pet("Luna", "cat", 7)
    luna.add_task(Task("Feed Luna", 10, 1, "morning"))
    luna.add_task(Task("Litter clean", 10, 2, "any"))
    luna.add_task(Task("Brush Luna", 10, 4, "evening"))
    owner.add_pet(rex)
    owner.add_pet(luna)
    return Scheduler(owner, "priority").build_schedule(), owner


def _scenario_only_optional_skipped():
    owner = Owner("Aayush", 40)
    mochi = Pet("Mochi", "cat", 3)
    mochi.add_task(Task("Feed", 10, 1, "morning"))
    mochi.add_task(Task("Litter clean", 10, 2, "morning"))
    mochi.add_task(Task("Play", 15, 3, "evening"))
    mochi.add_task(Task("Decorative grooming", 30, 5, "evening"))  # optional, won't fit
    owner.add_pet(mochi)
    return Scheduler(owner, "priority").build_schedule(), owner


def _scenario_recurring_overflow():
    owner = Owner("Aayush", 60)
    flopsy = Pet("Flopsy", "rabbit", 2)
    flopsy.add_task(RecurringTask("Feed hay", 10, 1, "any", times_per_day=3))
    flopsy.add_task(RecurringTask("Out-of-cage exercise", 30, 2, "any", times_per_day=2))
    owner.add_pet(flopsy)
    return Scheduler(owner, "priority").build_schedule(), owner


# ── Per-scenario assertions ───────────────────────────────────────────

def _assert_baseline(result: AgentResult) -> List[str]:
    """Default assertion: all 3 evaluator checks pass."""
    failures: List[str] = []
    if result.confidence < 1.0:
        failures.append(
            f"confidence below 1.0 ({result.confidence:.2f}); failed: {result.eval_failed}"
        )
    if result.error:
        failures.append(f"agent reported error: {result.error}")
    return failures


def _assert_critical_named(must_name: List[str]):
    """Assert that at least one of the candidate task titles is named.

    Used when sort tiebreaking makes it nondeterministic which of several
    equally-eligible critical tasks gets skipped.
    """
    def inner(result: AgentResult) -> List[str]:
        failures = _assert_baseline(result)
        issues_lower = result.issues.lower()
        if not any(term.lower() in issues_lower for term in must_name):
            failures.append(
                f"Issues did not name any of the expected skipped critical "
                f"task(s): {must_name}"
            )
        return failures
    return inner


def _assert_no_critical_flag(result: AgentResult) -> List[str]:
    """For healthy schedules: Issues should NOT contain 'CRITICAL'."""
    failures = _assert_baseline(result)
    if "CRITICAL" in result.issues:
        failures.append("Issues contained CRITICAL flag for a healthy schedule")
    return failures


# ── Scenarios ────────────────────────────────────────────────────────

SCENARIOS: List[Scenario] = [
    Scenario(
        name="healthy_single_dog",
        description="Single dog, all tasks fit, no skips",
        build=_scenario_healthy_single_dog,
        assertions=_assert_no_critical_flag,
    ),
    Scenario(
        name="critical_medication_skipped",
        description="Budget too tight; one Critical medication is skipped",
        build=_scenario_critical_medication_skipped,
        assertions=_assert_critical_named(["Heartworm pill", "Insulin shot"]),
    ),
    Scenario(
        name="over_budget_multi_pet",
        description="Two pets, schedule severely over budget",
        build=_scenario_over_budget_multi_pet,
        assertions=_assert_baseline,
    ),
    Scenario(
        name="only_optional_skipped",
        description="Only an Optional task is skipped (acceptable)",
        build=_scenario_only_optional_skipped,
        assertions=_assert_no_critical_flag,
    ),
    Scenario(
        name="recurring_overflow",
        description="RecurringTask expansion exceeds budget",
        build=_scenario_recurring_overflow,
        assertions=_assert_baseline,
    ),
]


# ── Runner ───────────────────────────────────────────────────────────

def main() -> int:
    """Run all scenarios. Exits with code 0 on full pass, 1 otherwise."""
    print("=" * 70)
    print("PawPal+ AI Evaluation Harness")
    print(
        f"Mode: {'MOCK' if ai_engine.is_mock_mode() else 'LIVE API'}    "
        f"Scenarios: {len(SCENARIOS)}"
    )
    print("=" * 70)

    results = []
    for i, sc in enumerate(SCENARIOS, 1):
        # Clear cache between scenarios so each runs fresh.
        ai_engine.clear_cache()
        schedule, owner = sc.build()
        result = run_agent(schedule, owner)
        failures = sc.assertions(result)
        passed = not failures
        results.append((sc, result, failures, passed))

        status = "PASS" if passed else "FAIL"
        retry = "retry" if result.retry_used else "no-retry"
        print(
            f"{i}. {sc.name:<32} {status}  "
            f"conf={result.confidence:.2f}  {retry}  "
            f"skipped={len(schedule.skipped_tasks)}  retrieved={len(result.retrieved)}"
        )
        if failures:
            for f in failures:
                print(f"     - {f}")

    print("-" * 70)
    n_passed = sum(1 for _, _, _, p in results if p)
    avg_conf = sum(r.confidence for _, r, _, _ in results) / len(results)
    print(f"Accuracy: {n_passed}/{len(SCENARIOS)}    Avg confidence: {avg_conf:.2f}")
    print("=" * 70)

    # Detailed per-scenario summary so a grader can see what each one tested.
    print()
    print("Scenario details:")
    for sc, result, failures, passed in results:
        print(f"  - {sc.name}: {sc.description}")
        if failures:
            print("    FAILURES:")
            for f in failures:
                print(f"      * {f}")

    return 0 if n_passed == len(SCENARIOS) else 1


if __name__ == "__main__":
    sys.exit(main())
