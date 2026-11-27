# app/services/chat_stream_service.py
import hashlib
import time
import json
import asyncio
from typing import AsyncIterator, Tuple, Optional, Any
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.redis.aio import AsyncRedisSaver
from langfuse.langchain import CallbackHandler
from langchain_core.tracers import LangChainTracer
import app.core.logger as logger
from app.core.settings import settings
from app.core.helpers.asymmetric_helper import sign_data_es256
from app.bootstrap.container import container
from app.graph import workflow
from app.services.background_tasks.rabbitmq_publisher import publish_extraction_task
from app.services.background_tasks.llm_queue_publisher import enqueue_llm_request
from app.services.job_result_store import wait_for_job, set_job_status
from redis.asyncio import Redis as AsyncRedis
from app.core.metrics import (
    AGENT_REQUESTS_TOTAL,
    AGENT_REQUEST_DURATION_SECONDS,
    AGENT_TTFT_SECONDS,
    NODE_DURATION_SECONDS,
    TOOL_CALL_DURATION_SECONDS,
)

logger_instance = logger.setup_app_logger("ChatStreamService")


async def _emit_quality_scores_to_langfuse(
    trace_id: str,
    final_state: dict,
) -> None:
    """Emit eval scores from agent graph to Langfuse as named scores.

    This runs fire-and-forget after the graph completes. Never blocks the streaming response.
    Scores pushed:
      - consistency_score   (0.0 – 1.0, from fact_checker node)
      - contradiction_count (int, from fact_checker node)
      - tool_quality        (1-10, from evaluator_agent node)
      - evidence_quality    (1-10, from evaluator_agent node)
      - citation_quality    (1-10, from evaluator_agent node)
      - freshness           (1-10, from evaluator_agent node)
      - forced_accept       (1.0 if rework limit reached with deficient response)
    """
    if not settings.langfuse.public_key:
        return
    try:
        from langfuse import Langfuse
        client = Langfuse(
            host=settings.langfuse.host,
            public_key=settings.langfuse.public_key,
            secret_key=settings.langfuse.secret_key,
        )
        fact_result = final_state.get("fact_check_result") or {}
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
            val = final_state.get(dim)
            if val is not None:
                client.score(
                    trace_id=trace_id,
                    name=label,
                    value=float(val),
                    data_type="NUMERIC",
                )
        if final_state.get("forced_accept"):
            client.score(
                trace_id=trace_id,
                name="forced_accept",
                value=1.0,
                data_type="NUMERIC",
                comment="Response was deficient but accepted due to rework limit. Requires human review.",
            )
        client.flush()
        logger_instance.info("[Langfuse] Eval scores emitted successfully.")
    except Exception as e:
        logger_instance.warning(f"[Langfuse Score Emit] Failed: {e}")


def _estimate_queue_wait() -> int:
    """
    Conservative static estimate of queue wait time in seconds.
    Returned to the client immediately when a job is enqueued so it
    can display a progress indicator.
    TODO (Sprint B): derive from live LLM_QUEUE_DEPTH metric and
    measured throughput for a dynamic per-request estimate.
    """
    return 30  # seconds


class ChatStreamService:
    def __init__(self, bg_tasks: Optional[set] = None):
        self._bg_tasks = bg_tasks if bg_tasks is not None else set()

    @property
    def graph(self):
        return workflow.agent_graph

    def generate_receipt(self, session_id: str, ai_full_response_text: str) -> dict:
        response_hash = hashlib.sha256(ai_full_response_text.encode('utf-8')).hexdigest()
        timestamp = int(time.time())
        data_to_sign = f"{session_id}:{timestamp}:{response_hash}"
        signature = sign_data_es256(data_to_sign, settings.security.ai_receipt_private_key.get_secret_value())
        
        return {
            "type": "receipt",
            "session_id": session_id,
            "timestamp": timestamp,
            "response_hash": response_hash,
            "signature": signature,
            "key_id": "secp256r1-default-key"
        }

    async def stream(
        self,
        user_id: str,
        session_id: str,
        prompt: str,
        is_cancelled_callback=None,
        source: str = "http",
    ) -> AsyncIterator[Tuple[str, Any]]:
        req_start_ts = time.perf_counter()
        first_chunk_recorded = False
        # Semantic cache
        try:
            cached_reply = await container.semantic_cache.get(prompt)
            if cached_reply:
                elapsed = time.perf_counter() - req_start_ts
                AGENT_TTFT_SECONDS.labels(source=source, cache_status="hit").observe(elapsed)
                AGENT_REQUEST_DURATION_SECONDS.labels(source=source, status="cache_hit").observe(elapsed)
                AGENT_REQUESTS_TOTAL.labels(source=source, status="cache_hit").inc()
                yield "chunk", cached_reply
                return
        except Exception as cache_err:
            logger_instance.warning(f"==> [StreamService] Semantic cache lookup failed: {cache_err}")

        # ISS-025 NOTE: Do NOT initialize `travel_slots` or `user_constraints` here.
        # Omitting them lets AsyncRedisSaver preserve accumulated multi-turn slots across turns.
        initial_state = {
            "messages": [HumanMessage(content=prompt)],
            "user_id": user_id,
            "session_id": session_id,
            "current_domain": "general_memory" if source == "http" else "travel",
            "complexity": "medium",
            "required_agents": [],
            "iteration_count": 0,
            "tool_call_count": 0,
            "action_history": [],
            "rework_count": 0,
            "tasks": [],
            "current_task_id": None,
        }

        # Deterministic A/B variant assignment (same session always → same variant)
        import hashlib as _hashlib
        _ab_variant = "model_b" if (int(_hashlib.md5(session_id.encode()).hexdigest(), 16) % 100) < 10 else "model_a"

        trace_config = {
            "recursion_limit": 100,  # Prevent GRAPH_RECURSION_LIMIT on multi-task ReAct plans
            "metadata": {
                "session_id": session_id,
                "user_id": user_id,
                "source": source,
                # A/B experiment metadata — used by Eval Pipeline Repo for variant filtering
                "experiment.variant": _ab_variant,
                "experiment.name": "model_comparison_v1",
            },
            "configurable": {
                "thread_id": f"{user_id}_{session_id}"
            }
        }

        langfuse_handler = None
        langsmith_tracer = None
        callbacks = []
        if source == "http":
            if settings.langfuse.public_key:
                try:
                    langfuse_handler = CallbackHandler(
                        host=settings.langfuse.host,
                        public_key=settings.langfuse.public_key,
                        secret_key=settings.langfuse.secret_key,
                    )
                    callbacks.append(langfuse_handler)
                except Exception as e:
                    logger_instance.warning(f"Failed to initialize Langfuse callback: {e}")
            if getattr(settings, "LANGSMITH_API_KEY", None):
                try:
                    langsmith_tracer = LangChainTracer(project_name="agent-ecosystem-prod")
                    callbacks.append(langsmith_tracer)
                except Exception as e:
                    logger_instance.warning(f"Failed to initialize LangSmith tracer: {e}")
            if callbacks:
                trace_config["callbacks"] = callbacks

        is_anonymous = user_id.startswith("anon_")
        final_state_messages = []
        final_graph_state = {}  # Populated from on_chain_end agent_graph event
        ai_full_response_text = ""
        resolved_domain = initial_state["current_domain"]
        stream_status = "completed"
        node_starts: dict[str, float] = {}
        tool_starts: dict[str, Tuple[str, float]] = {}

        _TRACKED_NODES = {
            "input_guardrail",
            "out_of_domain",
            "travel_react_agent",
            "planner",
            "direct_executor_init",
            "evaluator_agent",
            "task_manager",
            "finding_extractor",
            "fact_checker",
            "final_synthesizer",
            "support_agent",
            "clarification_agent",
            "action_tracker",
            "tools",
        }

        async def run_graph_stream(graph_instance):
            nonlocal ai_full_response_text, final_state_messages, resolved_domain, first_chunk_recorded, stream_status, final_graph_state
            async for event in graph_instance.astream_events(initial_state, version="v2", config=trace_config):
                if is_cancelled_callback and is_cancelled_callback():
                    stream_status = "cancelled"
                    logger_instance.info("==> [StreamService] Stream dropped by upstream.")
                    break
                
                kind = event["event"]
                run_id = event.get("run_id", "")
                name = event.get("name", "")

                if kind == "on_chain_start" and name in _TRACKED_NODES:
                    node_starts[run_id] = time.perf_counter()
                elif kind == "on_chain_end" and name in _TRACKED_NODES and run_id in node_starts:
                    NODE_DURATION_SECONDS.labels(node_name=name).observe(
                        time.perf_counter() - node_starts.pop(run_id)
                    )
                elif kind == "on_tool_start":
                    tool_starts[run_id] = (name or "unknown", time.perf_counter())
                elif kind == "on_tool_end" and run_id in tool_starts:
                    t_name, t_start = tool_starts.pop(run_id)
                    TOOL_CALL_DURATION_SECONDS.labels(tool_name=t_name, status="ok").observe(
                        time.perf_counter() - t_start
                    )
                elif kind == "on_tool_error" and run_id in tool_starts:
                    t_name, t_start = tool_starts.pop(run_id)
                    TOOL_CALL_DURATION_SECONDS.labels(tool_name=t_name, status="error").observe(
                        time.perf_counter() - t_start
                    )
                
                if kind == "on_chat_model_stream":
                    current_node = event.get("metadata", {}).get("langgraph_node", "")
                    if current_node not in ["final_synthesizer", "out_of_domain", "support_agent", "clarification_agent"]:
                        continue
                    content = event["data"]["chunk"].content
                    if content and isinstance(content, str):
                        if not first_chunk_recorded:
                            first_chunk_recorded = True
                            AGENT_TTFT_SECONDS.labels(source=source, cache_status="miss").observe(
                                time.perf_counter() - req_start_ts
                            )
                        ai_full_response_text += content
                        yield "chunk", content
                        
                elif kind == "on_chat_model_end":
                    current_node = event.get("metadata", {}).get("langgraph_node", "")
                    if current_node in ["final_synthesizer", "out_of_domain", "support_agent", "clarification_agent"]:
                        output = event.get("data", {}).get("output")
                        if output and hasattr(output, "response_metadata"):
                            finish_reason = output.response_metadata.get("finish_reason")
                            if finish_reason in ("length", "max_tokens"):
                                logger_instance.warning(f"⚠️ [TOKEN LIMIT EXCEEDED] max_completion_tokens exceeded in {current_node}")

                elif kind == "on_chain_end" and event["name"] == "agent_graph":
                    output_payload = event["data"]["output"]
                    final_state_messages = output_payload["messages"]
                    resolved_domain = output_payload.get("current_domain", resolved_domain)
                    # Capture full final state for Langfuse score emission after graph completes
                    final_graph_state = output_payload
                    
                    if not ai_full_response_text and final_state_messages:
                        last_msg = final_state_messages[-1]
                        if getattr(last_msg, "type", "") == "ai" and last_msg.content and isinstance(last_msg.content, str):
                            if not first_chunk_recorded:
                                first_chunk_recorded = True
                                AGENT_TTFT_SECONDS.labels(source=source, cache_status="miss").observe(
                                    time.perf_counter() - req_start_ts
                                )
                            ai_full_response_text += last_msg.content
                            yield "chunk", last_msg.content

        try:
            if settings.use_llm_queue:
                # ── ASYNC QUEUE PATH (Option C) ────────────────────────────
                # Determine priority: authenticated users → 2 (normal),
                # anonymous → 1 (low).  Retried jobs should pass priority=3
                # from the caller when that logic is added.
                _priority = 1 if is_anonymous else 2

                # Serialise the prompt as a minimal message list for the worker
                _messages = [{"role": "user", "content": prompt}]

                # Enqueue and immediately acknowledge receipt to the client
                job_id = await enqueue_llm_request(
                    session_id=session_id,
                    user_id=user_id,
                    messages=_messages,
                    tier=2,
                    priority=_priority,
                    extra_state={
                        "current_domain": resolved_domain,
                        "source": source,
                    },
                )
                # Mark status so result store knows this job exists
                async with AsyncRedis.from_url(settings.redis.url) as _redis_q:
                    await set_job_status(_redis_q, job_id, "queued")

                yield "queued", {
                    "job_id": job_id,
                    "estimated_wait_seconds": _estimate_queue_wait(),
                }
                logger_instance.info(
                    "==> [StreamService] Job enqueued job_id=%s session=%s priority=%d",
                    job_id, session_id, _priority,
                )

                # Long-poll Redis until worker writes the result
                async with AsyncRedis.from_url(settings.redis.url) as _redis_poll:
                    result = await wait_for_job(_redis_poll, job_id, timeout=120.0)

                if result is None:
                    stream_status = "error"
                    yield "error", f"Job {job_id} timed out waiting for LLM result"
                    return

                if result.get("status") == "error":
                    stream_status = "error"
                    yield "error", result.get("error", "LLM worker error")
                    return

                ai_full_response_text = result.get("content", "")
                if not first_chunk_recorded and ai_full_response_text:
                    first_chunk_recorded = True
                    AGENT_TTFT_SECONDS.labels(source=source, cache_status="miss").observe(
                        time.perf_counter() - req_start_ts
                    )
                yield "chunk", ai_full_response_text

            else:
                # ── SYNC SEMAPHORE PATH (existing behaviour, unchanged) ────
                if is_anonymous:
                    graph_run = self.graph.compile(name="agent_graph")
                    async for event_type, chunk in run_graph_stream(graph_run):
                        yield event_type, chunk
                else:
                    async with AsyncRedisSaver(redis_url=settings.redis.url) as saver:
                        graph_run = self.graph.compile(checkpointer=saver, name="agent_graph")
                        async for event_type, chunk in run_graph_stream(graph_run):
                            yield event_type, chunk

            if final_state_messages and not is_anonymous:
                task = asyncio.create_task(publish_extraction_task(user_id, session_id, resolved_domain))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

            if ai_full_response_text:
                try:
                    await container.semantic_cache.set(prompt, ai_full_response_text)
                except Exception as cache_err:
                    logger_instance.warning(f"==> [StreamService] Semantic cache write failed: {cache_err}")

                receipt = self.generate_receipt(session_id, ai_full_response_text)
                yield "receipt", receipt

        except Exception as e:
            stream_status = "error"
            logger_instance.error(f"==> [StreamService] Runtime exception: {str(e)}")
            yield "error", str(e)
        finally:
            total_elapsed = time.perf_counter() - req_start_ts
            AGENT_REQUEST_DURATION_SECONDS.labels(source=source, status=stream_status).observe(total_elapsed)
            AGENT_REQUESTS_TOTAL.labels(source=source, status=stream_status).inc()
            if langfuse_handler:
                try:
                    langfuse_handler.flush()
                    # Emit eval scores to Langfuse asynchronously (fire-and-forget, never blocks response)
                    _trace_id = getattr(langfuse_handler, "get_trace_id", lambda: None)()
                    if _trace_id and final_graph_state:
                        task = asyncio.create_task(
                            _emit_quality_scores_to_langfuse(_trace_id, final_graph_state)
                        )
                        self._bg_tasks.add(task)
                        task.add_done_callback(self._bg_tasks.discard)
                except Exception:
                    pass
