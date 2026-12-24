# app/core/langfuse_scores.py
"""
Shared fire-and-forget Langfuse quality score emitter.

Used by both:
- shadow_eval_worker.py (async evaluation consumer on eval.shadow queue)
- chat_stream_service.py (optional inline fallback if scores exist in final_state)
"""
from app.core.logger import setup_app_logger
from app.core.settings import settings

logger = setup_app_logger("LangfuseScores")


async def emit_quality_scores_to_langfuse(
    trace_id: str,
    eval_state: dict,
) -> None:
    """Emit eval scores from fact_checker and evaluator_agent to Langfuse as named scores.

    Scores pushed:
      - consistency_score   (0.0 - 1.0, from fact_checker node)
      - contradiction_count (int, from fact_checker node)
      - tool_quality        (1-10, from evaluator_agent node)
      - evidence_quality    (1-10, from evaluator_agent node)
      - citation_quality    (1-10, from evaluator_agent node)
      - freshness           (1-10, from evaluator_agent node)
      - forced_accept       (1.0 if rework limit reached with deficient response)
    """
    if not trace_id or not settings.langfuse.public_key:
        return
    try:
        from langfuse import Langfuse
        client = Langfuse(
            host=settings.langfuse.host,
            public_key=settings.langfuse.public_key,
            secret_key=settings.langfuse.secret_key,
        )
        fact_result = eval_state.get("fact_check_result") or {}
        if fact_result.get("consistency_score") is not None:
            client.score(
                trace_id=trace_id,
                name="consistency_score",
                value=float(fact_result["consistency_score"]),
                data_type="NUMERIC",
                comment=fact_result.get("verification_status", "verified"),
            )
        if fact_result.get("contradictions"):
            client.score(
                trace_id=trace_id,
                name="contradiction_count",
                value=float(len(fact_result["contradictions"])),
                data_type="NUMERIC",
            )
        for dim, label in [
            ("tool_quality_score", "tool_quality"),
            ("evidence_quality_score", "evidence_quality"),
            ("citation_quality_score", "citation_quality"),
            ("freshness_score", "freshness"),
        ]:
            val = eval_state.get(dim)
            if val is not None:
                client.score(
                    trace_id=trace_id,
                    name=label,
                    value=float(val),
                    data_type="NUMERIC",
                )
        if eval_state.get("forced_accept"):
            client.score(
                trace_id=trace_id,
                name="forced_accept",
                value=1.0,
                data_type="NUMERIC",
                comment="Response was deficient but accepted due to rework limit. Requires human review.",
            )
        client.flush()
        logger.info("[Langfuse] Eval scores emitted successfully for trace=%s.", trace_id)
    except Exception as e:
        logger.warning(f"[Langfuse Score Emit] Failed for trace={trace_id}: {e}")
