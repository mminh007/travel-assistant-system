# app/graph/nodes/guardrail.py
import hashlib
import json
from langchain_core.messages import SystemMessage, HumanMessage
from langchain_core.runnables import RunnableConfig

from app.graph.state import AgentState
from app.graph.config import get_structured_llm, invoke_llm_with_limit
from app.graph.schemas import InputGuardrailOutput
from app.graph.utils import (
    update_token_usage,
    load_agent_manifest_instructions,
    build_compact_history,
    merge_travel_slots,
    merge_user_constraints,
)
from app.core.settings import settings
from app.core.logger import setup_app_logger
from app.core.metrics import COMPLEXITY_DISTRIBUTION

logger = setup_app_logger("CognitiveNodes")

# Traffic split for A/B testing: 10% → model_b, 90% → model_a
_AB_TRAFFIC_SPLIT = 0.10
_AB_EXPERIMENT_NAME = "model_comparison_v1"


def _assign_ab_variant(session_id: str, traffic_split: float = _AB_TRAFFIC_SPLIT) -> str:
    """Deterministic A/B variant assignment based on session_id.

    Uses MD5 hashing to ensure the same session always maps to the same variant.
    This prevents users from seeing different model behaviors within the same session.

    Args:
        session_id: Unique session identifier (used as hash key)
        traffic_split: Fraction (0.0-1.0) of traffic routed to model_b. Default 10%.

    Returns:
        "model_b" if session is in treatment group, "model_a" otherwise.
    """
    hash_val = int(hashlib.md5(session_id.encode("utf-8")).hexdigest(), 16)
    return "model_b" if (hash_val % 100) < int(traffic_split * 100) else "model_a"


async def node_input_guardrail(state: AgentState, config: RunnableConfig = None):
    """
    Node 0: Input Guardrail. Classifies intent, checks if in domain, and incrementally
    maintains O(1) structured travel working memory (`travel_slots`, `user_constraints`)
    using a strictly token-bounded compact history window (ISS-025).
    """
    user_latest_message = state["messages"][-1].content
    manifest = load_agent_manifest_instructions()

    existing_slots = state.get("travel_slots") or {}
    existing_constraints = state.get("user_constraints") or []
    compact_history = build_compact_history(
        state.get("messages", []),
        max_turns=2,
        max_ai_chars=350,
        max_tokens=400,
    )

    guardrail_input_parts = []
    if existing_slots:
        guardrail_input_parts.append(
            f"<known_travel_slots>\n{json.dumps(existing_slots, ensure_ascii=False)}\n</known_travel_slots>"
        )
    if existing_constraints:
        guardrail_input_parts.append(
            "<known_constraints>\n" + "\n".join(f"- {c}" for c in existing_constraints) + "\n</known_constraints>"
        )
    if compact_history:
        guardrail_input_parts.append(f"<recent_conversation>\n{compact_history}\n</recent_conversation>")
    guardrail_input_parts.append(f"<current_user_message>\n{user_latest_message}\n</current_user_message>")
    guardrail_human_payload = "\n\n".join(guardrail_input_parts)

    try:
        structured_llm = get_structured_llm(1, InputGuardrailOutput, config)
        decision, usage = await invoke_llm_with_limit(1, structured_llm, [
            SystemMessage(
                content=(
                    f"{manifest}\n\n"
                    "Analyze `<current_user_message>` in the context of `<known_travel_slots>` and `<recent_conversation>`.\n"
                    "1. Determine if it is a travel booking/planning/faq request, a website usage question (`system_navigation_faq`), or out of domain.\n"
                    "   Note: Short follow-up replies providing travel parameters (e.g. '2 người, 3 ngày, 10 triệu, xe Long Vân') when `<known_travel_slots>` or `<recent_conversation>` is about travel ARE in-domain.\n"
                    "2. Extract any newly mentioned or updated travel parameters into `extracted_slots` (leave unmentioned fields as null) and any new preferences into `new_constraints`.\n"
                    "3. Write a self-contained `objective` that merges prior known destination/slots with the current message."
                )
            ),
            HumanMessage(content=guardrail_human_payload)
        ], config, max_tokens_override=settings.node_limits.input_guardrail, node_name="input_guardrail")
        logger.info(f"\n\n==> [PROCESS] INPUT_GUARDRAIL Initializing...")
        logger.info(f"    In Domain: [{decision.is_in_domain}] | Intent: {decision.intent_category.upper()} | Complexity: {decision.complexity.upper()}")
        logger.info(f"    Objective: {decision.objective}\n")

        extracted_dict = decision.extracted_slots.model_dump() if decision.extracted_slots else None
        merged_slots = merge_travel_slots(existing_slots, extracted_dict)
        merged_constraints = merge_user_constraints(existing_constraints, decision.new_constraints)
        if merged_slots:
            logger.info(f"    Travel Slots: {json.dumps(merged_slots, ensure_ascii=False)}")

        # Assign A/B variant once per session — deterministic hashing ensures consistency
        session_id = state.get("session_id") or "unknown"
        ab_variant = _assign_ab_variant(session_id)
        logger.info(f"    A/B Variant: {ab_variant} (experiment={_AB_EXPERIMENT_NAME}, session={session_id[:8]}...)")

        if not decision.is_in_domain:
            COMPLEXITY_DISTRIBUTION.labels(complexity="low", intent_category="out_of_domain").inc()
            return {
                "is_in_domain": False,
                "intent_category": "out_of_domain",
                "complexity": "low",
                "objective": "Decline request politely",
                "detected_language": decision.detected_language,
                "travel_slots": existing_slots,
                "user_constraints": existing_constraints,
                "model_variant": ab_variant,
                **update_token_usage(state, usage, node_name="input_guardrail")
            }

        COMPLEXITY_DISTRIBUTION.labels(
            complexity=decision.complexity or "medium",
            intent_category=decision.intent_category or "travel_faq",
        ).inc()
        return {
            "is_in_domain": decision.is_in_domain,
            "intent_category": decision.intent_category,
            "complexity": decision.complexity,
            "objective": decision.objective,
            "detected_language": decision.detected_language,
            "intent_confidence": decision.confidence,
            "ambiguity_reason": decision.ambiguity_reason,
            "travel_slots": merged_slots,
            "user_constraints": merged_constraints,
            "model_variant": ab_variant,
            **update_token_usage(state, usage, node_name="input_guardrail")
        }
    except Exception as route_err:
        logger.error(f"❌ [GUARDRAIL FAILURE] Defaulting to travel framework -> Trace: {str(route_err)}")
        return {
            "is_in_domain": True,
            "intent_category": "travel_faq",
            "complexity": "low",
            "detected_language": "English",
            "travel_slots": existing_slots,
            "user_constraints": existing_constraints,
            "model_variant": _assign_ab_variant(state.get("session_id") or "unknown"),
        }
