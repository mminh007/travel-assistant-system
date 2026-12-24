import os
import functools
import tiktoken
from app.graph.state import AgentState
from app.core.logger import setup_app_logger
from app.core.metrics import (
    NODE_INPUT_TOKENS,
    NODE_OUTPUT_TOKENS,
    TOKEN_USAGE_COUNTER,
    ESTIMATED_COST_GAUGE,
    COST_PER_TIER_HISTOGRAM,
)
from app.core.cost_model import get_token_cost
from app.core.settings import settings

logger = setup_app_logger("CognitiveUtils")

def update_token_usage(state: AgentState, usage, node_name: str = "unknown") -> dict:
    """
    Updates token usage in state AND emits Prometheus metrics.
    node_name: Node name for per-node analysis in Grafana.
    """
    # Resolve active model name for accurate pricing
    if settings.llm_provider == "vllm":
        model_name = settings.vllm.tier1_fast_model or settings.vllm.model if usage.tier == 1 else \
                     settings.vllm.tier2_balanced_model or settings.vllm.model
    else:
        model_name = settings.nine_router.tier1_fast_model if usage.tier == 1 else \
                     settings.nine_router.tier2_balanced_model

    cost_in, cost_out, cost = get_token_cost(model_name, usage.input_tokens, usage.output_tokens)

    if cost == 0.0 and usage.input_tokens > 0 and settings.llm_provider != "vllm":
        logger.warning(f"[CostModel] Unknown pricing for model '{model_name}' — cost tracked as $0")

    tier_str = str(usage.tier)

    # ─── PROMETHEUS METRICS ───
    NODE_INPUT_TOKENS.labels(node_name=node_name, tier=tier_str).observe(usage.input_tokens)
    NODE_OUTPUT_TOKENS.labels(node_name=node_name, tier=tier_str).observe(usage.output_tokens)
    if usage.input_tokens > 0:
        TOKEN_USAGE_COUNTER.labels(tier=tier_str, token_type="input").inc(usage.input_tokens)
    if usage.output_tokens > 0:
        TOKEN_USAGE_COUNTER.labels(tier=tier_str, token_type="output").inc(usage.output_tokens)
    if cost > 0:
        ESTIMATED_COST_GAUGE.observe(cost)
        COST_PER_TIER_HISTOGRAM.labels(tier=tier_str).observe(cost)

    # ─── STRUCTURED LOG (TOKEN_AUDIT) ───
    # Fixed format so the analyzer script can parse it
    logger.info(
        f"[TOKEN_AUDIT] "
        f"node={node_name} | "
        f"tier={usage.tier} | "
        f"in={usage.input_tokens} | "
        f"out={usage.output_tokens} | "
        f"cost_usd={cost:.6f}"
    )

    tier_prefix = f"tier{usage.tier}"
    in_key = f"{tier_prefix}_input_tokens"
    out_key = f"{tier_prefix}_output_tokens"
    return {
        in_key: (state.get(in_key) or 0) + usage.input_tokens,
        out_key: (state.get(out_key) or 0) + usage.output_tokens,
        "estimated_cost_usd": (state.get("estimated_cost_usd") or 0.0) + cost
    }

def prune_messages_by_token_limit(messages: list, max_tokens: int, model_name: str) -> list:
    """Ensures message history strictly respects context window boundaries while preserving SystemMessage and initial HumanMessage."""
    if not messages:
        return messages
    try:
        encoding = tiktoken.encoding_for_model(model_name)
    except KeyError:
        encoding = tiktoken.get_encoding("o200k_base")

    def _msg_tokens(m) -> int:
        content = m.content if isinstance(m.content, str) else str(m.content or "")
        extra = str(getattr(m, "tool_calls", "") or "")
        return len(encoding.encode(content)) + len(encoding.encode(extra)) + 8

    # Always reserve space for leading SystemMessage and initial HumanMessage if present
    pinned_prefix = []
    idx = 0
    if idx < len(messages) and getattr(messages[idx], "type", "") == "system":
        pinned_prefix.append(messages[idx])
        idx += 1
    if idx < len(messages) and getattr(messages[idx], "type", "") == "human":
        pinned_prefix.append(messages[idx])
        idx += 1

    rest_msgs = messages[idx:]
    total_tokens = sum(_msg_tokens(m) for m in pinned_prefix)

    keep_messages = []
    for msg in reversed(rest_msgs):
        msg_tok = _msg_tokens(msg)
        if total_tokens + msg_tok > max_tokens and keep_messages:
            break
        keep_messages.insert(0, msg)
        total_tokens += msg_tok

    # Drop any leading ToolMessages whose parent AIMessage was pruned
    while keep_messages and getattr(keep_messages[0], "type", "") == "tool":
        keep_messages.pop(0)

    return pinned_prefix + keep_messages


def build_compact_history(
    messages: list,
    max_turns: int = 2,
    max_ai_chars: int = 350,
    max_tokens: int = 400,
    model_name: str = "gpt-4o",
) -> str:
    """
    ISS-025 FIX: Builds a strictly token-bounded plain-text digest of the most recent
    prior conversation turns EXCLUDING the latest user message.

    Guarantees O(1) context overhead for input_guardrail and planner_agent even on
    very long conversations (50+ turns):
    - Drops all ToolMessage and intermediate tool-calling AIMessage entries.
    - Retains at most `max_turns` prior User/Assistant pairs.
    - Truncates verbose Assistant responses to `max_ai_chars`.
    - Enforces a hard `max_tokens` ceiling using tiktoken.
    """
    if not messages or len(messages) <= 1:
        return ""

    prior_messages = messages[:-1]
    filtered: list[tuple[str, str]] = []
    for m in prior_messages:
        m_type = getattr(m, "type", "")
        content = m.content if isinstance(m.content, str) else ""
        if not content.strip():
            continue
        if m_type == "human":
            text = content.strip()
            if len(text) > 400:
                text = text[:400].rstrip() + "... [truncated]"
            filtered.append(("User", text))
        elif m_type == "ai":
            if getattr(m, "tool_calls", None):
                continue
            snippet = content.strip()
            if len(snippet) > max_ai_chars:
                snippet = snippet[:max_ai_chars].rstrip() + "... [truncated]"
            filtered.append(("Assistant", snippet))

    recent = filtered[-(max_turns * 2):]
    if not recent:
        return ""

    try:
        encoding = tiktoken.encoding_for_model(model_name)
    except KeyError:
        encoding = tiktoken.get_encoding("o200k_base")

    def _count_tokens(text: str) -> int:
        return len(encoding.encode(text))

    lines: list[str] = []
    used_tokens = 0
    for role, text in reversed(recent):
        line = f"{role}: {text}"
        toks = _count_tokens(line)
        if used_tokens + toks > max_tokens:
            if not lines:
                # Truncate the single most recent line to stay strictly within max_tokens
                encoded = encoding.encode(line)[:max(1, max_tokens)]
                lines.insert(0, encoding.decode(encoded))
            break
        lines.insert(0, line)
        used_tokens += toks

    return "\n".join(lines)


def merge_travel_slots(
    existing: dict | None,
    extracted: dict | None,
) -> dict:
    """
    ISS-025 FIX: Incrementally merges newly extracted travel slots into existing
    O(1) working memory.
    - Non-null new values override existing values.
    - Null/empty new values preserve existing values.
    - Switching `destination` to a different city clears city-dependent slots
      (`accommodation_pref`, `transport_mode`) to avoid stale cross-city carryover.
    """
    merged = dict(existing or {})
    incoming = {
        k: v for k, v in (extracted or {}).items()
        if v not in (None, "", [])
    }

    old_dest = str(merged.get("destination") or "").strip().lower()
    new_dest = str(incoming.get("destination") or "").strip().lower()
    if old_dest and new_dest and old_dest != new_dest:
        merged.pop("accommodation_pref", None)
        merged.pop("transport_mode", None)

    merged.update(incoming)
    return merged


def merge_user_constraints(
    existing: list[str] | None,
    incoming: list[str] | None,
    max_items: int = 8,
) -> list[str]:
    """
    ISS-025 FIX: Deduplicates and bounds user travel constraints to at most `max_items`
    most recent entries so working memory stays strictly O(1).
    """
    combined = list(existing or []) + list(incoming or [])
    deduped: list[str] = []
    seen_lower: set[str] = set()
    for item in combined:
        clean = str(item or "").strip()
        if not clean:
            continue
        key = clean.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            deduped.append(clean)
    return deduped[-max_items:]

def _build_task_context(state: AgentState) -> str:
    """
    Builds a plain-text task context block for injection into executor system prompts.

    REPLACES: _build_executor_instructions() which previously appended JSON formatting
    directives alongside task context — the root cause of JSONDecodeError failures
    when executors generated Markdown or code snippet responses.

    Executors now receive ONLY task context; JSON formatting is never requested here.
    Structured extraction is performed downstream by node_finding_extractor.
    """
    tasks = state.get("tasks", [])
    current_task_id = state.get("current_task_id")

    completed_findings = []
    for t in tasks:
        if t.get("status") == "completed" and t.get("findings"):
            for f in t["findings"]:
                confidence = f.get("confidence", 0.0) if isinstance(f, dict) else getattr(f, "confidence", 0.0)
                stmt = f.get("statement", "") if isinstance(f, dict) else getattr(f, "statement", "")
                completed_findings.append(f"  - Task {t['id']}: {stmt} (confidence: {confidence:.2f})")

    active_task = next((t for t in tasks if t["id"] == current_task_id), None) if current_task_id else None

    parts = []
    if active_task:
        parts.append(f"CURRENT ACTIVE TASK: {active_task['desc']}")
    if completed_findings:
        parts.append("PRIOR TASK FINDINGS (for context):\n" + "\n".join(completed_findings))

    return "\n\n".join(parts) if parts else ""

@functools.lru_cache(maxsize=1)
def load_agent_manifest_instructions(file_path: str = "workflow.md") -> str:
    """
    Extracts baseline operational principles from the external Markdown manifest.
    Cached after first read — manifest is static for the lifetime of the process.
    """
    if os.path.exists(file_path):
        with open(file_path, "r", encoding="utf-8") as f:
            logger.info("==> [Manifest] Loaded workflow.md into cache.")
            return f.read()
    return "You are a highly capable engineering AI assistant."
