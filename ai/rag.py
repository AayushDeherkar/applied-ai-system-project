"""Multi-source knowledge retrieval for PawPal+.

Three independent retrieval signals are combined:
    1. Species lookup    -- For each pet in the schedule, pull its species file.
    2. Task-type matching -- Map task titles to keywords (feed, walk, medication,
                              grooming, play, litter, cage), then return the
                              matching subsections from any species/general file.
    3. Emergency rules    -- Always included when any Critical (priority=1)
                              task was skipped, OR when total over-budget by 30%+.

Knowledge files use a `## heading` per snippet, which makes deterministic
keyword matching trivial. No embeddings, no model downloads.

This is the "RAG" half of the AI layer. The retrieved snippets are passed
verbatim into the user prompt so the LLM grounds its analysis in them.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from pawpal_system import Owner, Schedule


# Default knowledge directory (sibling of `ai/`)
KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent / "knowledge"


# Map task-title keywords to subsection-heading keywords.
# Lowercased substring match on both sides. Order matters: earlier rules win
# when a task title hits multiple categories.
TASK_TYPE_KEYWORDS = {
    "medication":  ["medication"],
    "medicine":    ["medication"],
    "pill":        ["medication"],
    "insulin":     ["medication"],
    "feed":        ["feeding"],
    "breakfast":   ["feeding"],
    "dinner":      ["feeding"],
    "meal":        ["feeding"],
    "walk":        ["walking", "exercise"],
    "exercise":    ["walking", "exercise"],
    "groom":       ["grooming"],
    "brush":       ["grooming"],
    "bath":        ["grooming"],
    "play":        ["play", "socialization"],
    "litter":      ["litter"],
    "cage":        ["cage_cleaning", "environment"],
    "tank":        ["tank_maintenance", "water_quality"],
    "vet":         ["vet_visits", "medication"],
}


# Threshold for treating "over-budget" as severe enough to surface emergency rules.
OVER_BUDGET_THRESHOLD_PCT = 30


# ── Snippet container ────────────────────────────────────────────────

@dataclass
class Snippet:
    """A single retrieved knowledge chunk."""
    source: str        # filename (e.g., "dog_care.txt")
    heading: str       # subsection heading (e.g., "feeding")
    body: str          # body text
    match_reason: str  # why it was retrieved (for transparency / UI)

    def to_text(self) -> str:
        return f"[{self.source} :: {self.heading}] {self.body}"


# ── File parser ──────────────────────────────────────────────────────

def _parse_knowledge_file(path: Path) -> dict:
    """Parse a knowledge file into {heading: body}.

    Files use the format:
        ## heading
        body line 1
        body line 2

        ## another_heading
        ...
    """
    if not path.exists():
        return {}
    sections: dict = {}
    current_heading = None
    current_lines: List[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            if current_heading is not None:
                sections[current_heading] = "\n".join(current_lines).strip()
            current_heading = m.group(1).lower()
            current_lines = []
        elif current_heading is not None:
            current_lines.append(line)
    if current_heading is not None:
        sections[current_heading] = "\n".join(current_lines).strip()
    return sections


# ── Retriever ────────────────────────────────────────────────────────

class Retriever:
    """Loads knowledge files once, retrieves relevant snippets per schedule."""

    def __init__(self, knowledge_dir: Optional[Path] = None) -> None:
        self.knowledge_dir = Path(knowledge_dir) if knowledge_dir else KNOWLEDGE_DIR
        self._cache: dict[str, dict[str, str]] = {}
        self._load_all()

    def _load_all(self) -> None:
        """Eagerly load every .txt file under knowledge_dir."""
        if not self.knowledge_dir.exists():
            return
        for path in sorted(self.knowledge_dir.glob("*.txt")):
            self._cache[path.name] = _parse_knowledge_file(path)

    def available_sources(self) -> List[str]:
        return sorted(self._cache.keys())

    def retrieve(
        self,
        schedule: "Schedule",
        owner: "Owner",
        enabled: bool = True,
    ) -> List[Snippet]:
        """Return snippets relevant to this schedule.

        Args:
            schedule: The Schedule built by the deterministic scheduler.
            owner:    The Owner (so we can see species across all pets).
            enabled:  If False, return an empty list. This is what powers the
                      "without RAG" branch in the README diff demo.
        """
        if not enabled:
            return []

        snippets: List[Snippet] = []
        seen: set = set()  # (source, heading) dedupe

        # Signal 1: species files (one snippet per top-level heading per species)
        species_seen: set = set()
        for pet in owner.pets:
            species = pet.species.lower()
            if species in species_seen:
                continue
            species_seen.add(species)
            fname = f"{species}_care.txt"
            sections = self._cache.get(fname, {})
            for heading, body in sections.items():
                key = (fname, heading)
                if key in seen:
                    continue
                seen.add(key)
                snippets.append(Snippet(
                    source=fname,
                    heading=heading,
                    body=body,
                    match_reason=f"species:{species}",
                ))

        # Signal 2: task-type keywords. Restricted to files matching a species
        # actually present in the owner's pets, plus general_care.txt -- otherwise
        # a dog-only schedule pulls in noisy cat/fish/bird snippets.
        all_tasks = list(schedule.scheduled_tasks) + list(schedule.skipped_tasks)
        target_headings: set = set()
        for task in all_tasks:
            title_lower = task.title.lower()
            for kw, headings in TASK_TYPE_KEYWORDS.items():
                if kw in title_lower:
                    target_headings.update(headings)

        relevant_files = {f"{s}_care.txt" for s in species_seen} | {"general_care.txt"}
        for fname, sections in self._cache.items():
            if fname not in relevant_files:
                continue
            for heading, body in sections.items():
                if heading.lower() in target_headings:
                    key = (fname, heading)
                    if key in seen:
                        continue
                    seen.add(key)
                    snippets.append(Snippet(
                        source=fname,
                        heading=heading,
                        body=body,
                        match_reason=f"task-type:{heading}",
                    ))

        # Signal 3: emergency rules if any Critical was skipped OR severely over budget
        had_critical_skip = any(t.priority == 1 for t in schedule.skipped_tasks)
        total_demand = schedule.total_minutes_used + sum(
            t.duration_minutes for t in schedule.skipped_tasks
        )
        budget = max(schedule.available_minutes, 1)
        over_budget_pct = ((total_demand - budget) / budget) * 100

        if had_critical_skip or over_budget_pct > OVER_BUDGET_THRESHOLD_PCT:
            sections = self._cache.get("emergency_rules.txt", {})
            for heading, body in sections.items():
                key = ("emergency_rules.txt", heading)
                if key in seen:
                    continue
                seen.add(key)
                reason = []
                if had_critical_skip:
                    reason.append("critical-skipped")
                if over_budget_pct > OVER_BUDGET_THRESHOLD_PCT:
                    reason.append(f"over-budget:{over_budget_pct:.0f}%")
                snippets.append(Snippet(
                    source="emergency_rules.txt",
                    heading=heading,
                    body=body,
                    match_reason=",".join(reason),
                ))

        return snippets

    @staticmethod
    def to_prompt_text(snippets: List[Snippet]) -> str:
        """Render a list of snippets as a single string for the user prompt."""
        if not snippets:
            return "(no knowledge retrieved)"
        return "\n".join(f"- {s.to_text()}" for s in snippets)
