"""PawPal+ AI layer.

Adds an LLM-powered analysis pass on top of the deterministic scheduler.
Components:
    ai_engine  -- Anthropic API wrapper with mock-mode, caching, logging
    rag        -- Multi-source knowledge retrieval (species + task-type + emergency)
    prompts    -- System prompt and few-shot examples
    agent      -- Orchestrates: retrieve -> analyze -> verify -> retry
    evaluator  -- Deterministic reliability checks on agent output
"""
