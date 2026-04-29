# PawPal+ AI: Intelligent Pet Care Planner

An applied AI system that takes a deterministic pet-care scheduler and adds a knowledge-aware reasoning layer on top: retrieval-augmented analysis, an agent loop with self-checking, and a deterministic reliability harness. Built as the final project for AI 110.

---

## Base project (Modules 1-3)

This project extends **PawPal+** from Module 2 — a rule-based scheduling system that organizes pet care tasks for an owner using a greedy algorithm based on priority, duration, and time preferences. The original capabilities were: task scheduling, recurring task expansion, conflict detection, and timeline generation. The original limitation was that the scheduler had no intelligence — it could not reason about whether a schedule was *good*, adapt to species-specific needs, or validate its own decisions.

This final project adds an AI layer that reasons over the scheduler's output, retrieves relevant pet-care knowledge, and produces specific, verified recommendations.

---

## What the system does

After the existing scheduler builds a daily plan, the AI layer:

1. **Retrieves** species-specific care knowledge from a local knowledge base, plus emergency rules when a Critical task was skipped.
2. **Analyzes** the schedule via one structured LLM call that produces three labeled sections: `Analysis`, `Issues`, `Recommendations`.
3. **Verifies** the output deterministically — does it name skipped Critical tasks? Does it contain at least one actionable suggestion? Did it hallucinate any pet or task names?
4. **Retries once** if confidence is below 0.7, feeding the failed checks back into a refinement prompt.

The result is rendered alongside the existing schedule in the Streamlit UI with a confidence score, the three "agent steps" as expandable sections, and full transparency into which knowledge snippets were retrieved.

---

## Architecture

```mermaid
flowchart TD
    User[User<br/>Streamlit UI] --> Sched

    subgraph Det["Deterministic core (unchanged Module 2)"]
        Sched[Scheduler<br/>greedy + priority]
        Sched --> Schedule[Schedule<br/>scheduled / skipped tasks]
    end

    Schedule --> Agent

    subgraph AI["AI layer (new)"]
        Agent[Agent loop<br/>orchestrator]
        Agent --> RAG[RAG Retriever<br/>3 signals: species + task-type + emergency]
        RAG --> KB[(Knowledge files<br/>dog/cat/bird/fish/rabbit<br/>+ emergency_rules<br/>+ general_care)]
        Agent --> LLM[LLM call<br/>Anthropic Claude<br/>or MOCK_MODE]
        LLM --> Parse[Parse 3 sections<br/>Analysis / Issues / Recommendations]
        Parse --> Eval[Evaluator<br/>3 deterministic checks]
        Eval -- "confidence < 0.7" --> Retry[Refinement prompt]
        Retry --> LLM
    end

    Eval --> Out[AgentResult<br/>+ confidence score<br/>+ retrieved sources]
    Out --> User
```

> A PNG export of this diagram lives at `assets/architecture.png` (regenerate by opening [`assets/architecture.mmd`](assets/architecture.mmd) in [mermaid.live](https://mermaid.live) and exporting).

The deterministic scheduler (left, gray) is untouched from Module 2. The AI layer (right, blue) takes its output, retrieves knowledge, runs a single structured LLM call, parses the three-section response, and verifies it deterministically. A low confidence score triggers one refinement retry.

```
ai/
  ai_engine.py    Anthropic API wrapper + MOCK_MODE + caching + logging
  rag.py          Multi-source retriever (species + task-type + emergency)
  prompts.py      System prompt + few-shot examples + refinement prompt
  agent.py        Orchestrator: retrieve → LLM → parse → verify → retry
  evaluator.py    Three deterministic reliability checks
knowledge/
  dog_care.txt, cat_care.txt, bird_care.txt, fish_care.txt, rabbit_care.txt
  emergency_rules.txt
  general_care.txt
evaluate.py       AI-layer test harness (5 scenarios)
app.py            Streamlit UI (extended with AI Insights panel)
test_pawpal.py    Original 53 scheduler tests (unchanged, still pass)
```

---

## Setup

```bash
# 1. Clone
git clone https://github.com/<you>/applied-ai-system-final.git
cd applied-ai-system-final

# 2. Install
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

# 3. Configure (pick ONE of the two options):
#    Option A: real LLM
cp .env.example .env
# then edit .env and set ANTHROPIC_API_KEY=sk-ant-...

#    Option B: no key needed — runs end-to-end with deterministic mocks
export MOCK_MODE=1

# 4. Run
streamlit run app.py     # full UI
python evaluate.py       # AI-layer test harness (5 scenarios)
pytest test_pawpal.py    # original 53 scheduler tests
python demo.py           # CLI demo of the scheduler only
```

The app defaults to mock mode when no `ANTHROPIC_API_KEY` is set, so a grader can clone and run with zero configuration.

---

## Sample interactions

### Example 1 — Critical medication skipped (the dangerous case)

**Input:** Dog "Buddy", 30 min budget, three tasks: morning walk (30 min, High), feed breakfast (10 min, Critical), heartworm pill (5 min, Critical).

**Scheduler output:** Walks gets dropped (it's the lowest priority + longest), feed and medication get scheduled.

**AI output (Mock mode):**

```
## Analysis
This schedule covers Buddy with 2 task(s) scheduled and 1 skipped,
using 15/30 minutes of available time.

## Issues
- "Morning walk" was skipped for Buddy (priority 2); deferrable but worth noting.

## Recommendations
- Per dog-care guidelines (walking), review whether the current schedule
  meets routine needs for Buddy.

Confidence: 1.00 (3/3 checks passed)
Retrieved: dog_care.txt::walking, dog_care.txt::medication,
           emergency_rules.txt::skipped_medication, ... (11 total)
```

### Example 2 — Healthy single-cat schedule

**Input:** Cat "Mochi", 90 min budget, three tasks: feed (10, Critical), litter (10, High), play (15, Medium).

**AI output:**

```
## Analysis
This schedule covers Mochi with 3 task(s) scheduled and 0 skipped,
using 35/90 minutes of available time.

## Issues
No issues detected.

## Recommendations
- Per cat-care guidelines (feeding), review whether the current schedule
  meets routine needs for Mochi.

Confidence: 1.00 (3/3 checks passed)
```

### Example 3 — Multi-pet over-budget day

**Input:** Dog "Rex" + Cat "Luna", 30 min budget, 5 tasks totaling 70 min.

The schedule fits the two Critical feeds and Rex's walk; defers Luna's litter clean and grooming. Emergency rules surface because the schedule is 130% over budget.

```
Confidence: 1.00, Retrieved: 17 snippets (dog_care all 6 + cat_care all 6
+ emergency_rules all 5)
```

---

## RAG impact

This is the measurable demonstration of why retrieval matters. Same input schedule, same model, RAG toggled.

**Without RAG:**

```
## Recommendations
- Maintain the current rhythm for "Heartworm pill"; consistency is more
  important than exact duration per general-care guidelines.
```

**With RAG (3 retrieval signals: species + task-type + emergency):**

```
## Recommendations
- Per dog-care guidelines (walking), review whether the current schedule
  meets routine needs for Buddy.

Retrieved: dog_care.txt :: walking, feeding, medication, grooming, play,
           senior_dogs;  emergency_rules.txt :: skipped_critical,
           skipped_medication, over_budget_threshold, escalation, limits
```

The retrieval grounds the analysis in species-specific norms (dog-care vs generic care) and surfaces emergency rules the base prompt would have missed entirely.

The retriever uses **three independent signals**, which is what earns the RAG-enhancement stretch:

1. **Species lookup** — every pet in the schedule pulls its species's knowledge file.
2. **Task-type matching** — task title keywords (feed, walk, medication, grooming, litter, cage, tank) map to subsection headings, scoped to relevant species files only.
3. **Emergency rules** — `emergency_rules.txt` is automatically included when any Critical task was skipped *or* when the schedule is over-budget by more than 30%.

---

## Specialization (few-shot prompting)

`ai/prompts.py` includes three few-shot examples that teach the model to (a) flag skipped Critical tasks loudly, (b) handle a healthy schedule without manufacturing problems, and (c) cite retrieved guidelines by source. Toggle `Use few-shot specialization` in the sidebar to see the effect.

The few-shot examples lock the output into a fixed `## Analysis / ## Issues / ## Recommendations` structure that `agent.py` parses deterministically. Without them, the model is more likely to produce free-form prose that the evaluator can't verify.

---

## Reliability and evaluation

### Three deterministic checks (`ai/evaluator.py`)

The verifier is intentionally LLM-free — a self-check that uses the same model that produced the output to judge it would be circular. Every check is a pure-Python function over the parsed output and the input schedule:

1. `check_critical_skips_named` — every Critical (priority=1) skipped task must appear by title in the Issues section.
2. `check_has_actionable_suggestion` — Recommendations must contain a sentence with an imperative verb plus a real entity (pet name, task title, or guideline citation).
3. `check_no_hallucinated_names` — quoted task titles must exist in the input; capitalized words used in pet-name positions ("for X", "X's", "X needs/is/should…") must match a real pet.

Confidence score = passed_checks / 3. Below 0.7, the agent retries once with a refinement prompt that includes the failed-check messages verbatim.

### Eval harness (`evaluate.py`)

```
$ python evaluate.py
======================================================================
PawPal+ AI Evaluation Harness
Mode: MOCK    Scenarios: 5
======================================================================
1. healthy_single_dog               PASS  conf=1.00  no-retry  skipped=0
2. critical_medication_skipped      PASS  conf=1.00  no-retry  skipped=1
3. over_budget_multi_pet            PASS  conf=1.00  no-retry  skipped=2
4. only_optional_skipped            PASS  conf=1.00  no-retry  skipped=1
5. recurring_overflow               PASS  conf=1.00  no-retry  skipped=1
----------------------------------------------------------------------
Accuracy: 5/5    Avg confidence: 1.00
======================================================================
```

Scenarios cover: a healthy single pet, a critical medication skip, a multi-pet over-budget day, an only-optional-skip case, and a `RecurringTask` overflow. Each runs the full pipeline (RAG → LLM → evaluator → optional retry) and asserts both the deterministic checks pass and scenario-specific phrases appear.

### Logging

Every LLM call logs latency, token counts, cache/mock status, and a prompt hash:

```
[22:13:42] [pawpal.ai] INFO: Agent: retrieved 6 snippets (rag_enabled=True)
[22:13:42] [pawpal.ai] INFO: LLM call ok (model=claude-haiku-4-5, latency=812ms,
                              in=1240, out=180, key=a466e5e5...)
[22:13:42] [pawpal.ai] INFO: Agent: first-pass confidence=1.00, passed=[...]
```

### Original scheduler tests still pass

The 53 pytest tests from Module 2 are untouched and still pass — the AI layer is purely additive and never modifies the scheduler.

---

## Design decisions

**One LLM call, three "steps".** An earlier draft used three sequential LLM calls (analyze → critique → suggest). I collapsed it to one structured call with three labeled sections because (a) it is 3× cheaper and faster, (b) the LLM naturally produces all three sections together when prompted with few-shot examples, and (c) the agent's *real* multi-step structure lives in the verifier+retry loop, not in the LLM itself.

**Deterministic verifier, not LLM-as-judge.** Using the same model to verify its own output is circular — a hallucinating model can hallucinate a "yes, this is correct." All three reliability checks run as plain Python.

**Mock mode is first-class.** Any grader without an API key sees the same end-to-end behavior. The mock isn't a stub — it's a schedule-aware response generator that flags real Critical skips, cites real retrieved snippets, and is itself verified by the evaluator. This way the *demonstration* of reliability is itself reliable.

**In-memory cache.** Streamlit reruns on every interaction. Without caching, every checkbox click would re-bill the API. The cache is keyed by `(model, system, user)` hash and lives for the process lifetime.

**Multi-source RAG, no embeddings.** Adding `sentence-transformers` would have meant ~500 MB of dependencies and a model download for retrieval that doesn't actually need semantic search — the knowledge base is small and structured. Three deterministic signals (species + task-type + emergency-rules trigger) are more transparent and reproducible.

---

## Testing summary

- 53/53 original scheduler unit tests pass (`pytest test_pawpal.py`).
- 5/5 AI-layer scenarios pass (`python evaluate.py`).
- The evaluator was adversarially tested: feeding it deliberately bad outputs (missing critical-skip mention, hallucinated pet name "Charlie", fake quoted task) correctly produces failure messages and lowers confidence.
- Mock mode produces the same all-pass results as the live API, so the system is gradable without a key.

---

## Stretch features

| Feature | Where it lives | What earns the points |
|---|---|---|
| RAG enhancement (+2) | `ai/rag.py`, `knowledge/` | Three retrieval signals over 7 knowledge files; before/after diff documented above |
| Agentic workflow (+2) | `ai/agent.py`, UI panel | Observable steps: retrieve → analyze → verify → optional retry; rendered as expandable sections in the UI |
| Specialization (+2) | `ai/prompts.py` | Few-shot examples lock the 3-section format; toggle visible in UI |
| Evaluation harness (+2) | `evaluate.py` | 5 scenarios, deterministic assertions, accuracy + average-confidence summary |

---
## Demo Link 
https://www.loom.com/share/47fb45b7a02a4ecaad7c814fe59f08f5

## Reflection

See [`reflection.md`](reflection.md) for the full reflection covering original-design decisions, AI collaboration during this project (one helpful suggestion, one flawed one), system limitations, and misuse considerations.
