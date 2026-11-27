# app/graph/nodes/synthesizer.py
import asyncio
import random
import re
from langchain_core.messages import HumanMessage, RemoveMessage
from langchain_core.runnables import RunnableConfig

from app.graph.state import AgentState
from app.graph.config import get_llm_instance, invoke_llm_with_limit
from app.graph.utils import update_token_usage
from app.core.metrics import (
    GRAPH_ITERATIONS,
    ITERATIONS_BY_COMPLEXITY,
    TOOL_CALLS_BY_COMPLEXITY,
    REWORK_CYCLES_BY_COMPLEXITY,
)
from app.core.settings import settings
from app.core.logger import setup_app_logger
from app.services.background_tasks.rabbitmq_publisher import publish_shadow_eval

logger = setup_app_logger("CognitiveNodes")

FINDING_CONFIDENCE_THRESHOLD = 0.5
_MAX_COLLECTED_OBSERVATIONS = 10
_MAX_OBSERVATION_CHARS = 1500

_URL_PATTERN = re.compile(r"https?://[^\s\)\]>\"']+")
_TAVILY_SOURCE_PATTERN = re.compile(
    r"Source:\s*(?P<title>.+?)\n\s*Link:\s*(?P<url>https?://\S+)",
    re.IGNORECASE,
)
_HOTEL_SOURCE_PATTERN = re.compile(r"🏨\s*\*\*(?P<name>[^*]+)\*\*")


def _extract_sources_from_tool_messages(messages: list) -> list[str]:
    """
    ISS-023 FIX: Extracts verifiable source references (Tavily titles + URLs,
    internal hotel catalog names) from ToolMessages BEFORE node_task_manager
    clears execution messages with RemoveMessage.
    """
    sources: list[str] = []
    seen: set[str] = set()

    for msg in messages or []:
        if getattr(msg, "type", "") != "tool":
            continue
        content = msg.content if isinstance(msg.content, str) else str(msg.content or "")
        if not content:
            continue

        matched_urls: set[str] = set()
        for match in _TAVILY_SOURCE_PATTERN.finditer(content):
            title = match.group("title").strip()
            url = match.group("url").strip().rstrip(".,;")
            matched_urls.add(url)
            entry = f"{title} — {url}"
            if entry not in seen:
                seen.add(entry)
                sources.append(entry)

        for url in _URL_PATTERN.findall(content):
            clean_url = url.rstrip(".,;")
            if clean_url not in matched_urls and clean_url not in seen:
                seen.add(clean_url)
                sources.append(clean_url)

        for h_match in _HOTEL_SOURCE_PATTERN.finditer(content):
            hotel_entry = f"Internal Hotel Database: {h_match.group('name').strip()}"
            if hotel_entry not in seen:
                seen.add(hotel_entry)
                sources.append(hotel_entry)

    return sources


async def node_final_synthesizer(state: AgentState, config: RunnableConfig = None):
    """
    Node: FINAL_SYNTHESIZER. Compiles the ultimate formatted response.
    Reads from completed task results, findings (including evidence), and verified sources
    to produce a polished, grounded Markdown answer.
    """
    logger.info(f"\n\n==> [PROCESS] FINAL_SYNTHESIZER Constructing final payload...")

    current_objective = state.get("objective", state["messages"][-1].content if state["messages"] else "")
    detected_language = state.get("detected_language", "English")
    tasks = state.get("tasks", [])

    all_findings = []
    all_finding_dicts = []
    all_results = []
    all_sources: list[str] = []
    seen_sources: set[str] = set()

    for t in tasks:
        if t.get("findings"):
            for f in t["findings"]:
                if isinstance(f, dict):
                    all_finding_dicts.append(f)
                elif hasattr(f, "model_dump"):
                    all_finding_dicts.append(f.model_dump())
                stmt = f.get("statement", "") if isinstance(f, dict) else getattr(f, "statement", "")
                evidence = f.get("evidence") if isinstance(f, dict) else getattr(f, "evidence", None)
                confidence = f.get("confidence", 1.0) if isinstance(f, dict) else getattr(f, "confidence", 1.0)
                line = f"- {stmt}"
                if evidence:
                    line += f" [Source: {evidence}]"
                if confidence < FINDING_CONFIDENCE_THRESHOLD:
                    line += " (⚠️ Unverified / Low Confidence)"
                all_findings.append(line)
        if t.get("sources"):
            for src in t["sources"]:
                if src and src not in seen_sources:
                    seen_sources.add(src)
                    all_sources.append(f"- {src}")
        if t.get("result"):
            all_results.append(f"### Task: {t['desc']}\n{t['result']}")

    findings_text = "\n".join(all_findings) if all_findings else "No key findings extracted."
    results_text = "\n\n".join(all_results) if all_results else "No detailed results available."
    sources_text = "\n".join(all_sources) if all_sources else "No verified external sources retrieved."

    synthesis_prompt = (
        "You are the FINAL_SYNTHESIZER. Create a highly polished, professional Markdown response "
        "that directly addresses the user's request.\n"
        f"CRITICAL LANGUAGE RULE: You MUST output your ENTIRE final response strictly in '{detected_language}'. "
        "Do NOT mix in English, Spanish, Chinese, or any other language (except proper nouns and standard travel terms like Check-in/Limousine).\n"
        "CRITICAL: Do NOT wrap the final response in a markdown code block (e.g. do not wrap the response with ```markdown or ```). Output plain Markdown text directly.\n"
        "CRITICAL GROUNDING & CONSISTENCY RULES:\n"
        "1. Rely ONLY on verified facts, prices, hotel names, and schedules present in <task_findings>, <task_results>, and <verified_sources>. "
        "If an item's exact price or schedule was NOT verified by a tool, explicitly label it as an approximate estimate that needs direct confirmation — NEVER invent firm prices.\n"
        "2. Verify itinerary logic: number of hotel nights MUST match trip length (e.g. 3 days = 2 nights, 4 days = 3 nights), "
        "and the return journey home MUST appear ONLY ONCE on the final day (never repeat departure home on intermediate days).\n"
        "3. Compile all real URLs and database sources from <verified_sources> and [Source: ...] into a 'Bibliography' section at the end. "
        "If <verified_sources> is empty, state clearly that no external source was retrieved.\n\n"
        "Synthesize the outputs from the completed tasks into a coherent and unified answer. "
        "Do not artificially separate the response into 'Key Findings' and 'Detailed Analysis' unless appropriate.\n\n"
        f"<user_objective>\n{current_objective}\n</user_objective>\n\n"
        f"<task_findings>\n{findings_text}\n</task_findings>\n\n"
        f"<task_results>\n{results_text}\n</task_results>\n\n"
        f"<verified_sources>\n{sources_text}\n</verified_sources>\n"
    )

    final_response, usage = await invoke_llm_with_limit(2, get_llm_instance(2, config), [HumanMessage(content=synthesis_prompt)], config, max_tokens_override=settings.node_limits.final_synthesizer, node_name="final_synthesizer")

    # Clean any leading/trailing markdown code fences as a failsafe
    if final_response and hasattr(final_response, "content") and isinstance(final_response.content, str):
        content = final_response.content.strip()
        if content.startswith("```markdown") and content.endswith("```"):
            content = content[11:-3].strip()
        elif content.startswith("```") and content.endswith("```"):
            content = content[3:-3].strip()
        final_response.content = content

    total_iterations = state.get("iteration_count", 0)
    complexity = state.get("complexity") or "medium"
    GRAPH_ITERATIONS.labels(domain=state.get("current_domain", "general_memory")).observe(total_iterations)
    ITERATIONS_BY_COMPLEXITY.labels(complexity=complexity).observe(total_iterations)
    TOOL_CALLS_BY_COMPLEXITY.labels(complexity=complexity).observe(state.get("tool_call_count", 0))
    # Sprint A: rework_count replaced by reask_count (max 1 re-ask, not a rework loop)
    REWORK_CYCLES_BY_COMPLEXITY.labels(complexity=complexity).observe(state.get("reask_count", 0))

    logger.info("    Process Complete. Handshake ready.\n\n")

    # ─── ISS-024 FIX: Publish end-to-end Shadow Eval on final response ───
    # Evaluates the actual final answer against MASTER OBJECTIVE with aggregated
    # tool observations and human-readable tool call logs (once per request instead
    # of per subtask — eliminates false DEFICIENT verdicts and cuts worker load ~4x).
    sample_rate = getattr(settings, "shadow_eval_sample_rate", 0.05)
    final_text_for_eval = (
        final_response.content
        if final_response and hasattr(final_response, "content") and isinstance(final_response.content, str)
        else ""
    )
    if final_text_for_eval and random.random() < sample_rate:
        asyncio.create_task(
            publish_shadow_eval(
                session_id=state.get("session_id") or "",
                trace_id=state.get("langfuse_trace_id") or "",
                objective=current_objective,
                executor_output=final_text_for_eval,
                findings=all_finding_dicts,
                tool_observations=list(state.get("collected_tool_observations") or []),
                complexity=complexity,
                action_history=list(state.get("tool_call_log") or []),
                eval_scope="final_response",
            )
        )
        logger.debug(
            f"[ShadowEval] Sampled final response for shadow eval "
            f"(rate={sample_rate:.0%}, session={(state.get('session_id') or '')[:8]})"
        )

    # Sprint A: Append disclaimer footer.
    # Since evaluation is now async (shadow eval worker), users receive responses
    # immediately. This disclaimer ensures transparency about AI-generated content.
    _DISCLAIMER = (
        "\n\n---\n"
        "*\u26a0\ufe0f This response is AI-generated and may contain inaccuracies. "
        "Please verify critical information (prices, availability, travel requirements) "
        "independently before making decisions.*"
    )
    if final_response and hasattr(final_response, "content") and isinstance(final_response.content, str):
        final_response.content = final_response.content + _DISCLAIMER

    return {
        "messages": [final_response],
        **update_token_usage(state, usage, node_name="final_synthesizer")
    }


async def node_task_manager(state: AgentState):
    """
    Node: TASK_MANAGER.
    Manages iterating through Planner tasks. Marks current as complete, advances pointer.

    REFACTORED: No longer performs JSON parsing from executor message content.
    Instead reads directly from state['raw_executor_output'] and state['extracted_findings'],
    which are set by node_finding_extractor. This eliminates the fragile try/except
    JSON parse that previously lost findings on any formatting error.
    """
    from langchain_core.messages import HumanMessage as _HM  # local import to avoid circular
    logger.info(f"\n\n==> [PROCESS] TASK_MANAGER Auditing task registry...")

    tasks = state.get("tasks", [])
    current_task_id = state.get("current_task_id")

    if not tasks:
        logger.info("    No tasks registered. Proceeding.")
        return {"current_task_id": None}

    # Read structured data directly from state — set by node_finding_extractor
    extracted_result = state.get("raw_executor_output") or state["messages"][-1].content
    extracted_findings = state.get("extracted_findings", [])

    # Locate the latest user prompt boundary so we only inspect ToolMessages from the current task
    last_human_idx = len(state["messages"]) - 1
    for i in range(len(state["messages"]) - 1, -1, -1):
        if getattr(state["messages"][i], "type", "") == "human" or isinstance(state["messages"][i], _HM):
            last_human_idx = i
            break
    current_task_messages = state["messages"][last_human_idx + 1:]
    extracted_sources = _extract_sources_from_tool_messages(current_task_messages)

    # ISS-024 FIX: Preserve raw ToolMessage observations across tasks BEFORE RemoveMessage wipes them
    new_tool_obs = [
        str(m.content)[:_MAX_OBSERVATION_CHARS]
        for m in current_task_messages
        if getattr(m, "type", "") == "tool" and m.content
    ]
    collected_obs = (
        list(state.get("collected_tool_observations") or []) + new_tool_obs
    )[-_MAX_COLLECTED_OBSERVATIONS:]

    updated_tasks = []
    for t in tasks:
        if t["id"] == current_task_id:
            t["status"] = "completed"
            t["result"] = extracted_result
            t["findings"] = extracted_findings
            t["sources"] = extracted_sources
        updated_tasks.append(t)

    next_task = next((t for t in updated_tasks if t.get("status") == "pending"), None)

    if next_task:
        logger.info(f"    Advancing to Next Task -> [{next_task['id']}]: {next_task['desc']}")
        # Context Sandboxing: clear execution messages generated during this task,
        # keeping the conversation history up to the latest user prompt
        messages_to_remove = [RemoveMessage(id=m.id) for m in current_task_messages if getattr(m, "id", None)]

        return {
            "tasks": updated_tasks,
            "current_task_id": next_task["id"],
            "iteration_count": 0,
            "tool_call_count": 0,
            # ISS-016 FIX: Reset action_history and reask_count between tasks.
            # ROOT CAUSE: action_history was NOT reset between tasks, so the
            # Duplicate Detection safeguard in evaluate_tool_hooks was blocking
            # tool calls in Task 2+ that matched parameters from Task 1 — even
            # though those are legitimate separate tasks. This caused 54 false
            # safeguard triggers in Vòng 2 (ISS-016).
            # reask_count must also reset so OutputGuardrail can re-ask once per task.
            # guardrail_passed resets to True (neutral, no re-ask pending).
            "action_history": [],
            "reask_count": 0,
            "guardrail_passed": True,
            "collected_tool_observations": collected_obs,
            # ISS-022 FIX: Remove stale rework_count reference left over from
            # pre-Sprint-A code. Sprint A removed needs_rework / rework_count
            # from AgentState, but node_task_manager still wrote rework_count=0
            # here — causing a KeyError or silent no-op depending on state schema.
            # Reset extraction state for the next task cycle
            "raw_executor_output": None,
            "extracted_findings": [],
            "messages": messages_to_remove
        }
    else:
        logger.info("    All tasks completed. Proceeding to synthesis.")
        return {
            "tasks": updated_tasks,
            "current_task_id": None,
            "collected_tool_observations": collected_obs,
        }
