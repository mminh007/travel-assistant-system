# app/graph/workflow.py
import os
from langgraph.graph import StateGraph, END
from langchain_core.runnables import RunnableConfig
from langgraph.prebuilt import ToolNode
import hashlib
from app.graph.state import AgentState
from app.graph.nodes import (
    node_input_guardrail,
    node_travel_react_agent,
    node_planner_agent,
    node_direct_executor_init,
    node_final_synthesizer,
    node_task_manager,
    node_finding_extractor,
    node_support_agent,
    node_clarification_agent,
)
from app.graph.nodes.output_guardrail import node_output_guardrail, route_from_output_guardrail
from langchain_core.messages import AIMessage
from langchain_core.messages import HumanMessage
from app.mcp.mcp_client import get_mcp_tools, set_active_mcp_tools, DynamicMcpClientManager
from app.mcp.local_tools import LOCAL_TOOLS
from app.graph.config import clear_bound_llm_cache
import asyncio
import weakref
from app.core.logger import setup_app_logger
from app.core.settings import settings
from app.core.metrics import FORCED_TERMINATION_TOTAL, DUPLICATE_TOOL_CALL_TOTAL, GRAPH_ITERATIONS

logger = setup_app_logger("WorkflowOrchestrator")

_dev_mcp_manager: DynamicMcpClientManager | None = None
_dev_mcp_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()
_dev_fallback_lock: asyncio.Lock | None = None

def _get_dev_lock() -> asyncio.Lock:
    """
    ISS-023 FIX: Python 3.10+ removed asyncio.Lock._loop, so checking
    `getattr(_dev_mcp_lock, '_loop', None) is not loop` always created a fresh
    Lock on every call — breaking mutual exclusion and causing concurrent DevGraph
    resets. Key locks per running event loop via WeakKeyDictionary instead.
    """
    global _dev_fallback_lock
    try:
        loop = asyncio.get_running_loop()
        lock = _dev_mcp_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _dev_mcp_locks[loop] = lock
        return lock
    except RuntimeError:
        if _dev_fallback_lock is None:
            _dev_fallback_lock = asyncio.Lock()
        return _dev_fallback_lock

async def _get_dev_tools() -> list:
    """
    Returns tools for the dev graph with session health checks.
    
    Logic:
    1. If there is no manager → create new and initialize.
    2. If already initialized → ping sessions to check if they are alive.
    3. If a session is dead (due to hot-reload resetting the asyncio context) → reset() and re-initialize.
    4. Synchronize loaded MCP tools into mcp_client.set_active_mcp_tools() so
       tool_registry.get_tools_by_domain() binds the exact same tools to the LLM.
    5. Always combine with LOCAL_TOOLS (also enforced in build_workflow).
    """
    global _dev_mcp_manager

    async with _get_dev_lock():
        # First initialization
        if _dev_mcp_manager is None:
            _dev_mcp_manager = DynamicMcpClientManager()

        did_reset = False
        # Health check if already initialized
        if _dev_mcp_manager._is_initialized and _dev_mcp_manager.sessions:
            sessions_alive = True
            for name, session in _dev_mcp_manager.sessions.items():
                try:
                    await asyncio.wait_for(session.list_tools(), timeout=2.0)
                except Exception as e:
                    logger.warning(f"[DevGraph] Session '{name}' health check failed: {e}")
                    sessions_alive = False
                    break

            if not sessions_alive:
                logger.warning("[DevGraph] Dead MCP session detected after hot-reload. Re-initializing...")
                await _dev_mcp_manager.reset()
                did_reset = True

        # Keep initialization serialized inside the loop lock so concurrent Studio
        # graph factory calls never race and spawn duplicate MCP subprocesses.
        mcp_tools = await _dev_mcp_manager.initialize_all_servers()
        set_active_mcp_tools(mcp_tools)
        if did_reset:
            clear_bound_llm_cache()

        merged = {t.name: t for t in (list(mcp_tools) + list(LOCAL_TOOLS))}
        return list(merged.values())

agent_graph = None

# ─── PHASE 1: COMPLEXITY-AWARE ROUTING ───
INTENT_CONFIDENCE_THRESHOLD = 0.70

def route_from_guardrail(state: AgentState) -> str:
    """Routes out of domain, to support agent, or to planner/direct init."""
    if not state.get("is_in_domain", True):
        return "out_of_domain"

    confidence = state.get("intent_confidence", 1.0)
    if confidence < INTENT_CONFIDENCE_THRESHOLD:
        return "clarification_agent"

    intent = state.get("intent_category", "")
    if intent == "system_navigation_faq":
        return "support_agent"

    complexity = state.get("complexity", "medium")
    if complexity == "low":
        return "direct_executor_init"
    return "planner"

# ─── PHASE 2: CONFIGURABLE HARD LIMITS ───
MAX_ITERATIONS  = 8    # Prevent infinite Thought/Action loops within a single task
MAX_TOOL_CALLS  = 10   # Prevent budget drain across the execution lifecycle
# MAX_REWORK_CYCLES removed — rework loop eliminated in Sprint A.
# Evaluation is now async (shadow eval worker) + online guardrail (output_guardrail node).

def generate_tool_hash(tool_name: str, args: dict) -> str:
    """Creates a unique deterministic hash for a tool call to detect exact duplicates."""
    raw_str = f"{tool_name}_{str(sorted(args.items()))}"
    return hashlib.md5(raw_str.encode()).hexdigest()

def evaluate_tool_hooks(state: AgentState) -> str:
    """
    Detects active tool calls while enforcing strict programmatic safeguards:
    Max Iterations, Budget Limits, and Duplicate Detection.
    """
    last_message = state["messages"][-1]
    session_id = state.get("session_id", "UNKNOWN_SESSION")
    domain = "travel_react_agent"

    if not hasattr(last_message, "tool_calls") or not last_message.tool_calls:
        # Executor is done — route to finding extractor before critic evaluation
        return "finding_extractor"

    # 1. MAX ITERATION & BUDGET SAFEGUARD
    if state.get("iteration_count", 0) >= MAX_ITERATIONS:
        logger.warning(f"🛑 [Safeguard Tripped] Session {session_id}: Max loops reached. Forcing termination.\n")
        FORCED_TERMINATION_TOTAL.labels(domain=domain, reason="max_iterations").inc()
        return "finding_extractor"  # Force extraction before critic

    if state.get("tool_call_count", 0) >= MAX_TOOL_CALLS:
        logger.warning(f"🛑 [Safeguard Tripped] Session {session_id}: Max tools budget reached. Forcing termination.\n")
        FORCED_TERMINATION_TOTAL.labels(domain=domain, reason="budget_depleted").inc()
        return "finding_extractor"

    action_history = state.get("action_history", [])

    # 2. DUPLICATE ACTION DETECTION
    for tool_call in last_message.tool_calls:
        t_hash = generate_tool_hash(tool_call['name'], tool_call['args'])
        if t_hash in action_history:
            logger.warning(f"🛑 [Duplicate Detection] Blocked redundant tool call: {tool_call['name']}\n")
            DUPLICATE_TOOL_CALL_TOTAL.labels(tool_name=tool_call['name']).inc()
            FORCED_TERMINATION_TOTAL.labels(domain=domain, reason="duplicate_action").inc()
            return "finding_extractor"

    tool_names = [t['name'] for t in last_message.tool_calls]
    logger.info(f"==> [Tool Action Dispatched] Session: {session_id} -> Executing: {tool_names}")
    return "execute_tools"

async def action_tracker_node(state: AgentState):
    """
    Interceptor node that updates workflow memory (action history, human-readable
    tool_call_log & counters) BEFORE executing the actual tools.
    """
    last_msg = state["messages"][-1]
    action_history = state.get("action_history", [])
    tool_call_log = list(state.get("tool_call_log") or [])
    tool_call_count = state.get("tool_call_count", 0)

    new_hashes = []
    new_call_logs = []
    if hasattr(last_msg, "tool_calls"):
        for tc in last_msg.tool_calls:
            new_hashes.append(generate_tool_hash(tc['name'], tc['args']))
            args_preview = ", ".join(
                f"{k}={repr(v)[:60]}" for k, v in (tc.get("args") or {}).items()
            )
            new_call_logs.append(f"{tc['name']}({args_preview})")
            tool_call_count += 1

    return {
        "action_history": action_history + new_hashes,
        "tool_call_log": (tool_call_log + new_call_logs)[-20:],
        "tool_call_count": tool_call_count
    }

def route_from_task_manager(state: AgentState) -> str:
    if state.get("current_task_id") is not None:
        return "travel_react_agent"
    return "final_synthesizer"

def build_workflow(mcp_tools: list):
    # ISS-023 FIX: Always register BOTH MCP tools and LOCAL_TOOLS (deduplicated by name)
    # in ToolNode so both DevGraph (LangGraph Studio) and Production (startup.py) can
    # execute search_hotel_database as well as MCP tools (search_web, etc.).
    merged_tools_by_name = {
        t.name: t for t in (list(mcp_tools or []) + list(LOCAL_TOOLS))
    }
    all_tools = list(merged_tools_by_name.values())
    logger.info(f"==> [Workflow] Building ToolNode with tools: {list(merged_tools_by_name.keys())}")

    # Initialize and configure the central tool interface
    tool_node = ToolNode(all_tools)
    workflow = StateGraph(AgentState)

    # Register the Master Router along with all domain-isolated specialist nodes
    async def node_out_of_domain(state):
        return {"messages": [AIMessage(content="I am a Travel AI Assistant. I can only help with hotel bookings, flight bookings, itineraries, and travel recommendations.")]}

    workflow.add_node("input_guardrail", node_input_guardrail)
    workflow.add_node("out_of_domain", node_out_of_domain)
    workflow.add_node("travel_react_agent", node_travel_react_agent)
    workflow.add_node("planner", node_planner_agent)
    workflow.add_node("direct_executor_init", node_direct_executor_init)
    workflow.add_node("task_manager", node_task_manager)
    workflow.add_node("finding_extractor", node_finding_extractor)
    workflow.add_node("output_guardrail", node_output_guardrail)  # Sprint A: online hot-path guard
    workflow.add_node("final_synthesizer", node_final_synthesizer)
    workflow.add_node("support_agent", node_support_agent)
    workflow.add_node("clarification_agent", node_clarification_agent)
    # NOTE: fact_checker + evaluator_agent are now async shadow eval (shadow_eval_worker.py).

    workflow.set_entry_point("input_guardrail")

    workflow.add_conditional_edges(
        "input_guardrail",
        route_from_guardrail,
        {
            "out_of_domain": "out_of_domain",
            "support_agent": "support_agent",
            "direct_executor_init": "direct_executor_init",
            "planner": "planner",
            "clarification_agent": "clarification_agent"
        }
    )

    workflow.add_edge("out_of_domain", END)
    workflow.add_edge("support_agent", END)
    workflow.add_edge("clarification_agent", END)

    workflow.add_edge("planner", "travel_react_agent")
    workflow.add_edge("direct_executor_init", "travel_react_agent")

    workflow.add_node("action_tracker", action_tracker_node)
    workflow.add_node("tools", tool_node)

    executor_map = {"execute_tools": "action_tracker", "finding_extractor": "finding_extractor"}
    workflow.add_conditional_edges("travel_react_agent", evaluate_tool_hooks, executor_map)

    workflow.add_edge("action_tracker", "tools")
    workflow.add_edge("tools", "travel_react_agent")

    # finding_extractor → output_guardrail → (pass) task_manager
    #                                       → (reask) travel_react_agent (max 1 re-ask)
    workflow.add_edge("finding_extractor", "output_guardrail")
    workflow.add_conditional_edges(
        "output_guardrail",
        route_from_output_guardrail,
        {
            "pass":  "task_manager",
            "reask": "travel_react_agent",
        }
    )

    workflow.add_conditional_edges(
        "task_manager",
        route_from_task_manager,
        {
            "travel_react_agent": "travel_react_agent",
            "final_synthesizer": "final_synthesizer"
        }
    )

    workflow.add_edge("final_synthesizer", END)
    return workflow

async def create_agent_graph(config: RunnableConfig | None = None):
    """
    Graph factory for LangGraph Studio / langgraph dev CLI.

    Uses _dev_mcp_manager (isolated from the production mcp_manager) to ensure:
    - Safe hot-reloading: sessions auto-recover when killed.
    - Actual tool calls work because the session stays alive throughout the runtime.
    - The production path is unaffected.
    """
    tools = await _get_dev_tools()
    workflow = build_workflow(tools)
    return workflow.compile()
