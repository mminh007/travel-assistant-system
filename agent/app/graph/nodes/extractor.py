# app/graph/nodes/extractor.py
import asyncio
import random
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig

from app.graph.state import AgentState
from app.graph.config import get_structured_llm, invoke_llm_with_limit
from app.graph.schemas import ExecutorOutput
from app.graph.utils import update_token_usage
from app.core.settings import settings
from app.core.logger import setup_app_logger
from app.services.background_tasks.rabbitmq_publisher import publish_shadow_eval

logger = setup_app_logger("CognitiveNodes")

# ISS-017: Shadow eval sample rate — publish only 5% of sub-tasks to the
# shadow eval queue. In Vòng 2 test, 100% sampling caused 471 background
# LLM calls competing with live user traffic on the same GPU.
# At 5% sample rate, shadow eval consumes ~24 background calls per 1000 tasks
# (down from 471), giving the GPU breathing room for real user requests.
_SHADOW_EVAL_SAMPLE_RATE: float = getattr(settings, "shadow_eval_sample_rate", 0.05)


async def node_finding_extractor(state: AgentState, config: RunnableConfig = None):
    """
    Node: FINDING_EXTRACTOR.

    PURPOSE — Separation of Content Generation from Information Extraction:
    Executor nodes (travel_react_agent) now
    produce free-form Markdown responses. This node reads that plain text and applies
    a dedicated, low-cost Tier-1 structured-output call to extract:
      - result_summary: a concise 1-3 sentence digest of the executor's answer
      - findings: a typed List[Finding] with statements, evidence, and confidence scores

    WHY THIS DESIGN:
    Previously, executors were prompted to output the entire answer inside a JSON string
    field (result: str). Code snippets, markdown headers, and unescaped quotes in that
    field caused frequent JSONDecodeError failures. By separating generation from
    extraction, executors can produce any format naturally; extraction is handled here
    where a short, well-scoped prompt reliably produces valid JSON via Function Calling.

    RESULT: Writes to state['raw_executor_output'] and state['extracted_findings'],
    which are consumed by node_task_manager (no JSON parsing from messages needed).

    SHADOW EVAL: After extraction, publishes a fire-and-forget event to the
    async shadow eval queue (eval.shadow) for background quality evaluation.
    This publish call is non-blocking and non-fatal — hot-path is never affected.
    """
    logger.info("==> [PROCESS] FINDING_EXTRACTOR Extracting structured findings from executor output...")

    executor_raw = state["messages"][-1].content

    extraction_prompt = (
        "You are a precise Information Extraction engine. Your ONLY job is to read the "
        "following executor response and extract structured data.\n"
        f"CRITICAL: All extracted findings and the result_summary MUST remain strictly in the user's language ({state.get('detected_language', 'the user language')}). Do NOT translate or summarize into Chinese.\n\n"
        "Extract:\n"
        "1. result_summary — a concise 1-3 sentence digest capturing the main answer or conclusion.\n"
        "2. findings — a list of key factual claims, each with:\n"
        "   - statement: a single, self-contained factual sentence\n"
        "   - evidence: a quote or citation from the text (optional)\n"
        "   - confidence: a float from 0.0 (uncertain) to 1.0 (certain)\n\n"
        f"<executor_output>\n{executor_raw}\n</executor_output>"
    )

    try:
        # Tier 1 (fast/cheap model) is sufficient — extraction is a short, focused call
        structured_extractor = get_structured_llm(1, ExecutorOutput, config)
        extraction, usage = await invoke_llm_with_limit(1, structured_extractor, [
            HumanMessage(content=extraction_prompt)
        ], config, max_tokens_override=settings.node_limits.finding_extractor, node_name="finding_extractor")
        raw_summary = extraction.result_summary
        findings = [f.model_dump() for f in extraction.findings]
        logger.info(f"    Extracted {len(findings)} finding(s). Summary: '{raw_summary[:80]}...'")
        token_update = update_token_usage(state, usage, node_name="finding_extractor")
    except Exception as e:
        logger.error(f"❌ [EXTRACTOR FAILURE] Falling back to raw executor text. Trace: {str(e)}")
        raw_summary = executor_raw
        findings = []
        token_update = {}

    # ─── Shadow Eval: fire-and-forget publish ───────────────────────────────
    # ISS-017: Publish only SHADOW_EVAL_SAMPLE_RATE % of sub-tasks (default 5%).
    # Previously published for 100% of tasks, causing 471 background LLM calls
    # competing with live traffic on the same GPU during Vòng 2 load test.
    # asyncio.create_task() ensures this NEVER blocks the hot-path response.
    # Failure is caught inside publish_shadow_eval and only logged — never raised.
    if random.random() < _SHADOW_EVAL_SAMPLE_RATE:
        tool_observations = [
            msg.content for msg in state.get("messages", [])
            if getattr(msg, "type", "") == "tool"
        ]
        asyncio.create_task(
            publish_shadow_eval(
                session_id=state.get("session_id", ""),
                trace_id=state.get("langfuse_trace_id", ""),
                objective=state.get("objective", ""),
                executor_output=raw_summary,
                findings=findings,
                tool_observations=tool_observations,
                complexity=state.get("complexity", "medium"),
            )
        )
        logger.debug(
            f"[ShadowEval] Sampled for shadow eval (rate={_SHADOW_EVAL_SAMPLE_RATE:.0%}, "
            f"session={state.get('session_id', '')[:8]})"
        )
    else:
        logger.debug(
            f"[ShadowEval] Skipped (not sampled, rate={_SHADOW_EVAL_SAMPLE_RATE:.0%})"
        )

    return {
        "raw_executor_output": raw_summary,
        "extracted_findings": findings,
        **token_update
    }
