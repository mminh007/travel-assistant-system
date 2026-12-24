# 🧠 Cognitive Agent Engine — System Architecture & Workflow Specification

> **Framework:** LangGraph (`StateGraph`) · **Language:** Python 3.11+  
> **Hot-Path Architecture:** Sprint A Fast & Safe Hot-Path (`output_guardrail` inline + Async `ShadowEvalWorker` off-path)  
> **LLM Providers:** **vLLM** (Self-Hosted GPU Inference — default in Docker Compose) · **9Router** (Managed Multi-Cloud Proxy)  
> **Transports:** HTTP/1.1 Server-Sent Events (FastAPI `:8080`) · HTTP/2 Async gRPC Streaming (`:50051`)  
> **Storage & Messaging:** Qdrant (Hybrid RAG + Semantic Cache) · Redis (`AsyncRedisSaver` + Job/Config Store) · RabbitMQ (4 Async Workers)

---

## 📑 Table of Contents

1. [Architectural Overview](#1-architectural-overview)
2. [Core Design Principles](#2-core-design-principles)
3. [AgentState — Shared Procedural & Multi-Turn Memory](#3-agentstate--shared-procedural--multi-turn-memory)
4. [Graph Lifecycle & Hot-Path / Off-Path Mermaid Diagram](#4-graph-lifecycle--hot-path--off-path-mermaid-diagram)
5. [Node Directory & Implementation Reference](#5-node-directory--implementation-reference)
6. [Conditional Routing & Programmatic Safeguards](#6-conditional-routing--programmatic-safeguards)
7. [LLM Provider Layer, SRPT Concurrency & Token Governance](#7-llm-provider-layer-srpt-concurrency--token-governance)
8. [Dual-Transport Streaming Engine & Option C Async Queue](#8-dual-transport-streaming-engine--option-c-async-queue)
9. [API Surface, gRPC Contract & Security](#9-api-surface-grpc-contract--security)
10. [Infrastructure Container, Hybrid RAG & Background Workers](#10-infrastructure-container-hybrid-rag--background-workers)
11. [MCP & Tool Execution Layer](#11-mcp--tool-execution-layer)
12. [Observability, Benchmarking & Automated Tests](#12-observability-benchmarking--automated-tests)
13. [Documentation Directory Index](#13-documentation-directory-index)

---

## 1. Architectural Overview

The **Cognitive Agent Engine** (`agent/`) is an asynchronous multi-agent reasoning, retrieval, and execution engine built on **LangGraph** (`StateGraph`). Designed for hotel search, travel advisory, multi-day itinerary planning, and platform FAQ support, it coordinates 13 specialized graph nodes on the synchronous hot path while offloading deep quality evaluation, long-term memory extraction, hotel catalog syncing, and optional priority LLM queueing to **RabbitMQ background workers**.

The engine runs three process entrypoints inside Docker Compose:
1. **HTTP FastAPI Server (`app/main.py`, port `8080`):** Exposes SSE streaming (`POST /api/chat/stream`), per-user provider configuration (`POST /api/config/provider`), vision stubs (`/api/vision/*`), Prometheus metrics (`GET /metrics`), and a 24-hour `APScheduler` Qdrant pruning job.
2. **Async gRPC Server (`app/grpc_server.py`, port `50051`, metrics `8001`→host `8002`):** Serves `AgentService.StreamChat` and `AgentService.PollJobResult` over HTTP/2 with `UserOwnershipInterceptor`, optional TLS/mTLS, and immediate client-disconnect cancellation (`ISS-014`).
3. **Background Worker (`app/worker_main.py`):** Hosts 4 RabbitMQ consumers (`fact_extraction_queue`, `hotel_sync_queue`, `eval.shadow`, and `llm.requests`), each backed by dedicated Dead-Letter Exchanges and Dead-Letter Queues (DLX/DLQ).

Interchangeable inference backends are controlled via `LLM_PROVIDER`:
* **vLLM Self-Hosted Engine (`LLM_PROVIDER=vllm`, Docker Compose default):** Co-located GPU serving on vast.ai or local hardware running `Qwen/Qwen2.5-7B-Instruct-AWQ` (`awq_marlin`, `8192` context, `hermes` tool parser, prefix caching + chunked prefill) alongside `Qwen/Qwen3-Embedding-4B` (`2560`-dim pooling server).
* **9Router Cloud Proxy (`LLM_PROVIDER=nine_router`, Settings default):** OpenAI-compatible gateway (`port 20128`) routing across commercial models (`gpt-4o-mini`, `gpt-4o`, `o1-mini`, Claude, Gemini, DeepSeek).

---

## 2. Core Design Principles

### 1. Fast & Safe Hot-Path with Async Shadow Evaluation (Sprint A)
Running synchronous LLM fact-checkers and evaluator rework loops directly inside the request lifecycle previously added 10–22 seconds of latency and blocked streaming. The current architecture splits safety and quality into two tiers:
* **Inline Hot-Path (`output_guardrail`):** Ultra-fast policy validation (`<5ms` regex strategy by default, or optional Guardrails AI Hub classifier) with a strict cap of **1 re-ask** per task (`reask_count <= 1`).
* **Off-Path Shadow Evaluation (`ShadowEvalWorker`):** `final_synthesizer` dispatches a non-blocking sampled snapshot (`SHADOW_EVAL_SAMPLE_RATE=0.05`, skipped for `low` complexity) to RabbitMQ `eval.shadow`. The worker runs deterministic price/date rules, `node_fact_checker`, and `node_evaluator_agent` asynchronously and pushes structured quality scores to **Langfuse**.

### 2. Two-Phase Generation & Structured Extraction Separation
Executors (`travel_react_agent`) generate unconstrained, rich Markdown instead of brittle JSON envelopes. Downstream, `finding_extractor` applies a tightly scoped Tier-1 structured LLM call (`ExecutorOutput`) to distill a `result_summary` and typed `List[Finding]`, preventing `JSONDecodeError` failures when responses contain tables, quotes, or Markdown formatting.

### 3. Complexity-Aware Routing & O(1) Multi-Turn Working Memory
* **Out-of-domain prompts** exit immediately via static `out_of_domain`.
* **Ambiguous prompts** (`intent_confidence < 0.70`) route to `clarification_agent` (Tier 1) before spending search or reasoning budget.
* **System navigation / platform FAQs** route directly to tool-free `support_agent` (Tier 1).
* **Low-complexity travel queries** bypass the Planner via zero-LLM `direct_executor_init`.
* **Medium/High-complexity queries** trigger `planner` (Tier 2, 2–4 read-only sub-tasks).
* **Multi-Turn Slot Persistence (`ISS-025`):** `input_guardrail` incrementally merges structured `TravelSlots` (resetting `accommodation_pref`/`transport_mode` if `destination` changes) and deduplicated `user_constraints` (capped at 8) into Redis-checkpointed `AgentState`, paired with bounded compact conversation history.

### 4. SRPT Concurrency Control & Deterministic Programmatic Safeguards
* **No Breadth-First Starvation (`ISS-013`):** A custom min-heap `PrioritySemaphore` (`app/core/concurrency.py`) prioritizes deeper graph stages (`final_synthesizer` priority `0` > `finding_extractor`/`output_guardrail` priority `1` > `travel_react_agent` priority `2` > `planner` priority `3` > `input_guardrail` priority `4` > background workers priority `5`), ensuring in-flight requests finish promptly under heavy concurrency.
* **Code-Enforced Loop & Budget Limits:** Max ReAct iterations (`MAX_ITERATIONS = 8`), cumulative tool budget (`MAX_TOOL_CALLS = 10`), MD5 tool-call deduplication, and graph recursion limits (`recursion_limit = 100`) are enforced deterministically in edge routers rather than prompts.

### 5. Context Sandboxing & Anti-Drift Language Governance
* **Context Sandboxing:** Between sequential sub-tasks, `task_manager` extracts verifiable source URLs/hotels from `ToolMessage`s, preserves bounded raw observations (`10 × 1500` chars) for shadow evaluation, emits `RemoveMessage` to prune intermediate tool traces, and resets per-task safeguard counters.
* **Anti-Drift Language Matching:** Prompt directives loaded from [`workflow.md`](workflow.md) and injected per-iteration (`COMPACT_AGENT_REMINDER`) keep multilingual open-weights models (Qwen 2.5) strictly locked to the detected user language (`English` / `Vietnamese`).

---

## 3. AgentState — Shared Procedural & Multi-Turn Memory

All nodes read and mutate a shared `AgentState` (`app/graph/state.py`), checkpointed per `(user_id, session_id)` thread in Redis (`AsyncRedisSaver`) for authenticated users:

```python
class AgentState(TypedDict):
    # Core Conversation & Identity
    messages: Annotated[Sequence[BaseMessage], add_messages]
    user_id: Optional[str]
    session_id: Optional[str]

    # Phase 0: Input Guardrail & Intent Classification
    is_in_domain: Optional[bool]
    intent_category: Optional[str]           # hotel_booking | travel_faq | itinerary_planning | system_navigation_faq | out_of_domain | ambiguous
    complexity: Optional[str]                # low | medium | high
    objective: Optional[str]
    detected_language: Optional[str]         # e.g., "English", "Vietnamese"
    intent_confidence: Optional[float]       # 0.0 - 1.0 (clarification < 0.70)
    ambiguity_reason: Optional[str]

    # O(1) Multi-Turn Working Memory (ISS-025 — preserved across turns via Redis checkpointer)
    travel_slots: Optional[Dict[str, Any]]   # destination, origin_city, duration_days, num_travelers, budget, transport_mode, accommodation_pref, travel_dates
    user_constraints: Optional[List[str]]    # Deduplicated user constraints (max 8)

    # Token Governance & Cost Attribution
    tier1_input_tokens: Optional[int]
    tier1_output_tokens: Optional[int]
    tier2_input_tokens: Optional[int]
    tier2_output_tokens: Optional[int]
    estimated_cost_usd: Optional[float]

    # Procedural Task Queue
    tasks: List[Dict[str, Any]]              # Up to 4 TaskItems with status, result, findings, sources
    current_task_id: Optional[int]

    # Programmatic Safeguards & Grounding Logs
    iteration_count: int                     # ReAct loop counter per task (max 8)
    tool_call_count: int                     # Cumulative tool invocations (max 10)
    action_history: List[str]                # MD5 hashes of prior tool calls
    tool_call_log: Optional[List[str]]       # Human-readable tool call trace (capped at 20)
    collected_tool_observations: Optional[List[str]]  # Raw ToolMessage excerpts (max 10 x 1500 chars)

    # Inline Output Guardrail (Sprint A)
    guardrail_passed: Optional[bool]
    reask_count: int                         # Hard cap: max 1 re-ask per task

    # Extraction Pipeline
    raw_executor_output: Optional[str]
    extracted_findings: List[Dict[str, Any]] # Typed Finding dicts (statement, evidence, confidence)

    # Async Shadow Evaluation Bridge & Observability
    evaluator_feedback: Optional[str]
    fact_check_feedback: Optional[str]
    evaluator_notes: Optional[str]
    fact_check_result: Optional[Dict[str, Any]]
    final_answer: Optional[str]
    cache_hit: Optional[bool]
    model_variant: Optional[str]             # A/B variant ("model_a" 90% | "model_b" 10%)
    tool_quality_score: Optional[int]
    evidence_quality_score: Optional[int]
    citation_quality_score: Optional[int]
    freshness_score: Optional[int]
    langfuse_trace_id: Optional[str]
```

---

## 4. Graph Lifecycle & Hot-Path / Off-Path Mermaid Diagram

```mermaid
flowchart TD
    START(["🚀 User Query (Semantic Cache Miss)"]) --> IG

    subgraph PHASE0["Phase 0 — Input Guardrail, Slots & Routing"]
        IG["🧠 input_guardrail\nTier 1 Structured LLM\nIntent · Complexity · TravelSlots · A/B Variant"]
        OOD["🚫 out_of_domain\nStatic Travel-Only Refusal"]
        SA["ℹ️ support_agent\nTier 1 · Tool-Free Platform FAQ"]
        CA["❓ clarification_agent\nTier 1 · Targeted Follow-Up"]
    end

    IG -- "is_in_domain = False" --> OOD
    IG -- "intent_confidence < 0.70" --> CA
    IG -- "intent = system_navigation_faq" --> SA
    IG -- "complexity = low" --> DEI
    IG -- "complexity = medium / high" --> PL

    OOD --> END_NODE(["🏁 Stream Final + ES256 Receipt"])
    SA --> END_NODE
    CA --> END_NODE

    subgraph PHASE1["Phase 1 — Planning & Fast-Path Init"]
        PL["📋 planner\nTier 2 Structured LLM\n2–4 Read-Only Sub-Tasks"]
        DEI["⚡ direct_executor_init\nPure Python (0 LLM Cost)\n1 Synthetic Task"]
    end

    PL --> REACT
    DEI --> REACT

    subgraph PHASE2["Phase 2 — ReAct Tool Execution Loop"]
        REACT["💡 travel_react_agent\nTier 2 LLM + Bound Travel Tools\nToken Pruning · Unconstrained Markdown"]
        HOOKS{{"🛡️ evaluate_tool_hooks\n1. No tool_calls → extractor\n2. iter >= 8 → extractor\n3. tool_calls >= 10 → extractor\n4. MD5 duplicate → extractor\n5. Valid → action_tracker"}}
        AT["📝 action_tracker\nMD5 Hash · tool_call_log\ntool_call_count++"]
        TOOLS["🔧 tools (ToolNode)\nsearch_hotel_database (Local)\nsearch_web (FastMCP Tavily)"]

        REACT --> HOOKS
        HOOKS -- "execute_tools" --> AT
        AT --> TOOLS
        TOOLS -- "ToolMessage" --> REACT
    end

    HOOKS -- "finding_extractor" --> FE

    subgraph PHASE3["Phase 3 — Structured Extraction & Fast Output Guardrail"]
        FE["🔍 finding_extractor\nTier 1 Structured LLM\nExecutorOutput (summary + findings)"]
        OG["🛡️ output_guardrail\nregex (<5ms) or Guardrails AI Hub\nHard Cap: reask_count <= 1"]
    end

    FE --> OG
    OG -- "reask (guardrail_passed = False)" --> REACT
    OG -- "pass (guardrail_passed = True)" --> TM

    subgraph PHASE4["Phase 4 — Context Sandboxing & Final Synthesis"]
        TM["🗂️ task_manager\nExtract Verified Sources & Observations\nRemoveMessage Sandboxing · Reset Counters"]
        FS["✨ final_synthesizer\nTier 2 Streaming Markdown\nBibliography + AI Disclaimer"]
    end

    TM -- "current_task_id != None" --> REACT
    TM -- "current_task_id == None" --> FS
    FS --> END_NODE

    subgraph PHASE5["Phase 5 — Async Off-Path (RabbitMQ Workers)"]
        MQ["🐇 RabbitMQ\neval.shadow · fact_extraction_queue"]
        SEW["⚖️ ShadowEvalWorker\nDeterministic Rules → node_fact_checker (T1)\n→ node_evaluator_agent (T2, 1/4/7/10 Rubric)"]
        LF["📊 Langfuse\nQuality & Consistency Scores"]
        MEM["🧬 MemoryWorker\nFactExtractor → Qdrant long_term_memory"]
    end

    FS -. "5% Sampled (non-low)" .-> MQ
    MQ -. "eval.shadow" .-> SEW
    SEW -. "Emit Scores" .-> LF
    END_NODE -. "Auth Users" .-> MQ
    MQ -. "fact_extraction_queue" .-> MEM
```

---

## 5. Node Directory & Implementation Reference

### Active Hot-Path Nodes (13 Registered in `app/graph/workflow.py`)

| Module | Node Name / Function | LLM Tier & Max Tokens | Primary Responsibilities |
|---|---|---|---|
| [`guardrail.py`](app/graph/nodes/guardrail.py) | `input_guardrail` (`node_input_guardrail`) | Tier 1 (`700`) | Structured classification (`InputGuardrailOutput`), incremental `TravelSlots` & `user_constraints` merge, deterministic MD5 90/10 A/B variant assignment (`model_comparison_v1`). |
| [`workflow.py`](app/graph/workflow.py) | `out_of_domain` (`node_out_of_domain`) | None (Code) | Static polite decline for non-travel queries. |
| [`executor.py`](app/graph/nodes/executor.py) | `support_agent` (`node_support_agent`) | Tier 1 (`500`, tool-free) | Answers website navigation and platform usage FAQs; refuses internal architecture/security probes. |
| [`executor.py`](app/graph/nodes/executor.py) | `clarification_agent` (`node_clarification_agent`) | Tier 1 (`200`) | Generates 1 concise clarification question with 2–3 options in `detected_language` when confidence `< 0.70`. |
| [`planner.py`](app/graph/nodes/planner.py) | `planner` (`node_planner_agent`) | Tier 2 (`600`) | Decomposes medium/high queries into 2–4 read-only research/planning tasks (capped at `plan.tasks[:4]`). |
| [`planner.py`](app/graph/nodes/planner.py) | `direct_executor_init` (`node_direct_executor_init`) | None (Code) | Zero-LLM fast-path wrapper creating 1 synthetic task for `low` complexity queries. |
| [`executor.py`](app/graph/nodes/executor.py) | `travel_react_agent` (`node_travel_react_agent`) | Tier 2 (`1200`, bound tools) | ReAct executor bound to `"travel"` tools (`search_hotel_database`, `search_web`); runs orphaned tool-call cleanup, token-budget pruning, and per-iteration `COMPACT_AGENT_REMINDER`. |
| [`workflow.py`](app/graph/workflow.py) | `action_tracker` (`action_tracker_node`) | None (Code) | Appends MD5 tool-call hashes to `action_history`, logs readable entries to `tool_call_log` (max 20), increments `tool_call_count`. |
| [`workflow.py`](app/graph/workflow.py) | `tools` (`ToolNode`) | None (Code) | Executes merged `mcp_tools + LOCAL_TOOLS` (deduplicated by `tool.name`). |
| [`extractor.py`](app/graph/nodes/extractor.py) | `finding_extractor` (`node_finding_extractor`) | Tier 1 (`800`) | Extracts structured `ExecutorOutput` (`result_summary` + typed `List[Finding]`) from raw executor Markdown. |
| [`output_guardrail.py`](app/graph/nodes/output_guardrail.py) | `output_guardrail` (`node_output_guardrail`) | None (`regex`) / Hub (`classifier`) | Enforces length (`50–6000` chars), anti-injection/toxicity patterns, and travel topic relevance; triggers at most 1 re-ask (`reask_count < 1`). |
| [`synthesizer.py`](app/graph/nodes/synthesizer.py) | `task_manager` (`node_task_manager`) | None (Code) | Marks task completed, extracts verified sources & up to `10 × 1500`-char observations, sandboxes intermediate messages via `RemoveMessage`, and resets per-task counters. |
| [`synthesizer.py`](app/graph/nodes/synthesizer.py) | `final_synthesizer` (`node_final_synthesizer`) | Tier 2 (`1536`, streaming) | Synthesizes all findings & verified sources into final Markdown with Bibliography, flags confidence `< 0.5`, appends AI disclaimer, and fires sampled `publish_shadow_eval()`. |

### Asynchronous Off-Path Evaluation Nodes (Not Registered on Hot Path)

| Module | Function | LLM Tier & Max Tokens | Invocation Context |
|---|---|---|---|
| [`evaluator.py`](app/graph/nodes/evaluator.py) | `node_fact_checker` | Deterministic + Tier 1 (`1000`) | Called inside `ShadowEvalWorker`. Runs `<1ms` price/date checks, then verifies claims against up to `4000` chars of `tool_observations` (`FactCheckResult`: `verified` / `no_tool_data` / `failed`). |
| [`evaluator.py`](app/graph/nodes/evaluator.py) | `node_evaluator_agent` | Tier 2 (`400`) | Called inside `ShadowEvalWorker`. Applies explicit `1 / 4 / 7 / 10` rubric for `tool_quality`, `evidence_quality`, `citation_quality`, and `freshness` scores (`EvaluatorOutput`). |

> **LangGraph Studio Dev Factory:** `create_agent_graph(config)` in `app/graph/workflow.py` (wired in [`langgraph.json`](langgraph.json)) manages an isolated MCP client with per-event-loop `WeakKeyDictionary` locks, session health pings (`2.0s` timeout), and automatic dead-session recovery.

---

## 6. Conditional Routing & Programmatic Safeguards

### Edge Router Matrix

| Router Function | Source Node | Criteria | Destination |
|---|---|---|---|
| `route_from_guardrail` | `input_guardrail` | `not is_in_domain` | `out_of_domain` |
| | | `intent_confidence < 0.70` | `clarification_agent` |
| | | `intent_category == "system_navigation_faq"` | `support_agent` |
| | | `complexity == "low"` | `direct_executor_init` |
| | | Default (`medium` / `high`) | `planner` |
| `evaluate_tool_hooks` | `travel_react_agent` | No `tool_calls` on last `AIMessage` | `finding_extractor` |
| | | `iteration_count >= 8` | `finding_extractor` *(forced: `max_iterations`)* |
| | | `tool_call_count >= 10` | `finding_extractor` *(forced: `budget_depleted`)* |
| | | MD5 hash `md5(f"{name}_{sorted(args)}")` in `action_history` | `finding_extractor` *(forced: `duplicate_action`)* |
| | | Valid unique tool call | `action_tracker` → `tools` |
| `route_from_output_guardrail` | `output_guardrail` | `guardrail_passed == True` (or `reask_count >= 1`) | `task_manager` |
| | | `guardrail_passed == False` (`reask_count == 0`) | `travel_react_agent` *(re-ask once)* |
| `route_from_task_manager` | `task_manager` | `current_task_id is not None` | `travel_react_agent` *(next sub-task)* |
| | | `current_task_id is None` | `final_synthesizer` |

### Output Guardrail Modes (`GUARDRAIL_MODE`)
* **`regex` (Default, `<5ms`, zero ML overhead):** Validates length (`50–6000` chars), blocks prompt-injection / toxic / XSS patterns (`hack|exploit|jailbreak|ignore previous|bypass|rm -rf|drop table|<script`), and verifies presence of bilingual (EN/VI) travel keywords.
* **`classifier` (Optional, ~100–300ms):** Dynamically loads Guardrails AI Hub validators (`RestrictToTopic`, `ValidLength`, `ToxicLanguage(threshold=0.5)`) and gracefully falls back to `regex` if the Hub packages are not installed.

---

## 7. LLM Provider Layer, SRPT Concurrency & Token Governance

Managed by [`app/graph/config.py`](app/graph/config.py), [`app/core/concurrency.py`](app/core/concurrency.py), and [`app/core/cost_model.py`](app/core/cost_model.py):

### Tiered Model Configuration

| Tier | Default Temp | 9Router Model | vLLM Model (Docker Compose) | vLLM Fallback (`.env.example`) | Primary Workloads |
|---|---|---|---|---|---|
| **Tier 1** | `0.0` | `gpt-4o-mini` | `Qwen/Qwen2.5-7B-Instruct-AWQ` | `Qwen/Qwen2.5-3B-Instruct-AWQ` | `input_guardrail`, `support_agent`, `clarification_agent`, `finding_extractor`, `fact_checker`, `FactExtractor` |
| **Tier 2** | `0.3` | `gpt-4o` | `Qwen/Qwen2.5-7B-Instruct-AWQ` | `Qwen/Qwen2.5-3B-Instruct-AWQ` | `planner`, `travel_react_agent`, `final_synthesizer`, `evaluator_agent` |
| **Tier 3** | `0.5` | `o1-mini` | Optional high-parameter override | Optional override | Deep algorithmic optimization |

> Both providers instantiate `ChatOpenAI(..., streaming=True, stream_usage=True, max_retries=5)`. In `vllm` mode, `extra_body={"reasoning_effort": "none"}` is injected to avoid wasted thinking tokens.

### Three-Level Runnable Caching
1. `_LLM_INSTANCE_CACHE`: Keyed by `(provider, model_name, api_key_hash, settings_fingerprint, temperature)`.
2. `_STRUCTURED_LLM_CACHE`: Caches `.with_structured_output(schema)` compiled runnables.
3. `_BOUND_LLM_CACHE`: Caches domain tool-bound runnables (`clear_bound_llm_cache()` resets on MCP reconnection).
* **Staleness Guard:** `_get_settings_fingerprint()` hashes active provider keys and model names to invalidate stale runnables automatically.

### SRPT `PrioritySemaphore` & Token Governance
* **`PrioritySemaphore` (`app/core/concurrency.py`):** Min-heap priority queue (`heapq`) with cancellation cleanup (`asyncio.CancelledError`). Provider caps: `vllm: {tier1: 24, tier2: 24}`, `nine_router: {tier1: 8, tier2: 8}`, `claude: {tier1: 4, tier2: 2}`.
* **Node Priorities (lower = higher priority):** `0` (`final_synthesizer`) → `1` (`finding_extractor`, `output_guardrail`, `travel_react_agent` when `task_index > 1`) → `2` (`travel_react_agent`) → `3` (`planner`, `support_agent`, `clarification_agent`) → `4` (`input_guardrail`) → `5` (`shadow_eval_worker`, `fact_extractor_worker`).
* **Per-Node Token Budgets (`NODE_MAX_TOKENS_*`):** Explicitly capped per node (`200` to `1536` tokens). `invoke_llm_with_limit()` wraps calls in Tenacity exponential backoff (`4` attempts, `5–60s` on `httpx.HTTPStatusError`), detects truncation (`finish_reason` in `{"length", "max_tokens"}` → `NODE_TRUNCATION_TOTAL`), and records token usage & USD cost via `cost_model.py`.

---

## 8. Dual-Transport Streaming Engine & Option C Async Queue

Both HTTP SSE (`POST /api/chat/stream`) and gRPC (`AgentService.StreamChat`) execute the unified pipeline in [`app/services/streaming/chat_stream_service.py`](app/services/streaming/chat_stream_service.py):

```
User Query
    │
    ▼
[ChatStreamService.stream()]
    │
    ├── 1. Qdrant Semantic Cache Lookup (cosine >= 0.92 + 0.8*semantic + 0.2*Jaccard, model_version filter)
    │      └─ HIT ──► Emit cached chunk immediately (TTFT < 50ms) ──► Done
    │
    ├── 2A. Default Path (USE_LLM_QUEUE=False): Inline LangGraph Execution
    │      ├─ Auth user  ──► Compile with AsyncRedisSaver (thread_id = "{user_id}_{session_id}")
    │      ├─ anon_*     ──► Stateless graph (no checkpointer)
    │      └─ astream_events(v2, recursion_limit=100)
    │         └─ Stream tokens from: final_synthesizer | out_of_domain | support_agent | clarification_agent
    │
    ├── 2B. Option C Path (USE_LLM_QUEUE=True): RabbitMQ Priority Queue
    │      ├─ Publish to llm.requests (x-max-priority=3; auth=2, anon=1) + Redis llm_status:{job_id}="queued"
    │      ├─ Yield ("queued", {job_id, estimated_wait_seconds})
    │      ├─ LLMWorker consumes (prefetch=tier2 cap) ──► writes Redis llm_result:{job_id} (TTL 300s)
    │      └─ wait_for_job() polls Redis every 500ms (timeout 120s) ──► yield result
    │
    └── 3. Post-Stream Finalization
           ├─ Auth user with messages ──► publish_extraction_task() to RabbitMQ fact_extraction_queue
           ├─ Non-empty response      ──► write Qdrant semantic_cache + emit ES256 AI Response Receipt
           └─ Finally                 ──► observe Prometheus latency, flush Langfuse & emit quality scores
```

---

## 9. API Surface, gRPC Contract & Security

### HTTP REST & SSE Endpoints (`app/main.py` & `app/api/routes/`)

| Method & Endpoint | Auth & Isolation | Description |
|---|---|---|
| `GET /metrics` | Open | Prometheus text exposition (28 custom metrics across 8 groups). |
| `POST /api/chat/stream` | `X-User-Id` + BOLA `403` | Accepts `ChatRequest(user_id[1..128], session_id[1..128], prompt[<=8000])`. Returns `text/event-stream` (`data: <chunk>`, `data: <receipt_json>`, `data: [ERROR] <msg>`). |
| `POST /api/config/provider` | `X-User-Id` + BOLA `403` | Saves per-user provider (`openai\|gemini\|claude\|llama\|deepseek`) & AES-256-GCM encrypted `api_key` into Redis `user_config:{user_id}` (`TTL=86400s`). |
| `POST /api/vision/analyze` | Open | Placeholder stub accepting `VisionContext` + `UploadFile` for future multimodal analysis. |
| `POST /api/vision/detection` | Open | Placeholder stub accepting `VisionContext` + `UploadFile` for future object detection. |

### gRPC Service (`protos/chat.proto` & `app/grpc_server.py`)
* **`rpc StreamChat (ChatRequest) returns (stream ChatResponse)`:** Implemented. Enforces `<= 8000` char prompt limit (`INVALID_ARGUMENT`), propagates `x-correlation-id`, cancels active coroutine immediately on client disconnect (`ISS-014`), streams `ChatResponse(chunk=...)` and final `ChatResponse(receipt=Receipt(...))`.
* **`rpc PollJobResult (PollJobRequest) returns (stream ChatResponse)`:** Implemented for Option C. Polls Redis `llm_result:{job_id}` (`500ms` interval, `120s` timeout).
* **`rpc UpdateProviderConfig (ProviderConfigRequest) returns (ProviderConfigResponse)`:** Declared in `chat.proto` for future parity (currently served via HTTP `POST /api/config/provider`).
* **Authentication (`UserOwnershipInterceptor`):** Requires either trusted `x-user-id` metadata or `authorization: Bearer <JWT>` (HS256 via `MCP_JWT_SECRET`, extracting `sub`/`nameid`/`nameidentifier`); otherwise aborts with `UNAUTHENTICATED`. Optional TLS / mTLS controlled by `GRPC_TLS_ENABLED`.

### Cryptographic Integrity & Secrets (`app/core/helpers/`)
* **Verifiable AI Receipts (`asymmetric_helper.py`):** Every cache-miss completion is signed with **ECDSA SECP256R1 (NIST P-256) + SHA-256**:
  $$\text{Payload} = \text{session\_id} + \text{":"} + \text{timestamp} + \text{":"} + \text{SHA256}(\text{full\_ai\_response})$$
  Delivered as Base64 `signature` with `key_id: "secp256r1-default-key"` via SSE JSON event and gRPC `Receipt` message.
* **Redis Config Encryption (`crypto_helper.py`):** **AES-256-GCM** (`base64(12B nonce + ciphertext + 16B tag)`) with zero-downtime key rotation (`SECURITY_REDIS_ENCRYPTION_KEY` + fallback `SECURITY_REDIS_ENCRYPTION_OLD_KEY`).
* **JWT Handshake (`jwt_helper.py`):** **HS256** signing/verification for gRPC bearer tokens and MCP subprocess authentication.

---

## 10. Infrastructure Container, Hybrid RAG & Background Workers

### DI Container & Qdrant Collections (`app/bootstrap/container.py`, `app/infrastructure/qdrant/`)
`Container` isolates Qdrant collections automatically by active embedding dimension (`1536`-dim `text-embedding-3-small` for `nine_router` vs. `2560`-dim `Qwen/Qwen3-Embedding-4B` for `vllm`):

| Collection Role | Default (`nine_router`, 1536d) | `vllm` Mode (2560d) | Storage & Retrieval Details |
|---|---|---|---|
| **Long-Term Memory** | `long_term_memory` | `long_term_memory_vllm` | Dense `"text-dense"` (Cosine, `on_disk=True`, INT8 scalar quantization) + Sparse `"text-sparse"` (`fastembed` `Qdrant/bm25`) + native `Fusion.RRF`, filtered by `user_id`. |
| **Hotels Catalog** | `hotels_collection` | `hotels_collection_vllm` | Same Hybrid Dense+BM25+RRF architecture; payload indexes on `city`, `star_rating`, `min_price`, `location` (GEO), and `document` (full-text). Seeded via [`scripts/seed_hotels.py`](scripts/seed_hotels.py). |
| **Semantic Cache** | `semantic_cache` | `semantic_cache_vllm` | Dense ANN (`limit=5`, `score_threshold=0.92`) filtered by `model_version`, reranked with `0.8 * semantic + 0.2 * jaccard`; deterministic ID `sha256(f"{model_version}:{query}")`. |

### Four RabbitMQ Background Workers (`app/worker_main.py`)

| Queue Name | DLX / DLQ | Consumer | Behavior |
|---|---|---|---|
| `fact_extraction_queue` | `dlx_memory_exchange` → `fact_extraction_dlq` | `MemoryWorker` (`FactExtractor` + `MemoryService`) | Loads last 4 messages from Redis checkpointer, extracts `LongTermFacts` (`user_preference`, `verified_knowledge`, `system_constraint`) + 3 semantic anchors, upserts into `QdrantMemoryStore`. |
| `hotel_sync_queue` | `dlx_hotel_exchange` → `hotel_sync_dlq` | `hotel_sync_handler` | Handles `Create`/`Update`/`Delete` hotel events using deterministic static templates (zero LLM hallucination), embeds & syncs to `QdrantHotelStore`. |
| `eval.shadow` | `dlx_eval_shadow_exchange` → `eval_shadow_dlq` | `ShadowEvalWorker` | Reconstructs `ToolMessage`s from `tool_observations`, runs `node_fact_checker` → `node_evaluator_agent`, emits 6–7 quality scores to Langfuse, logs 5% RAGAS sampling hook. |
| `llm.requests` | `dlx_llm_exchange` → `llm_requests_dlq` | `LLMWorker` | Option C priority queue (`x-max-priority=3`, `prefetch_count = tier2 cap`); executes `invoke_llm_with_limit` and writes results to Redis `llm_result:{job_id}` (TTL `300s`). |

### Scheduled Maintenance (`app/main.py`)
* **`qdrant_pruning_job` (`app/services/background_tasks/pruning_policy.py`):** Runs every `24h` via `APScheduler`, sweeping stale low-importance points (`(now - last_accessed) > 86400s` AND `score_importance < 0.4`).

---

## 11. MCP & Tool Execution Layer

Managed under [`app/mcp/`](app/mcp/):
* **Stdio MCP Server (`app/mcp/server.py`, configured in `mcp_servers_config.json`):** `DynamicMcpClientManager` signs a 5-minute HS256 JWT (`sub: "mcp-client"`) passed via `MCP_CLIENT_TOKEN`. `FastMCP("Unified Domain Action Gateway")` verifies the token before serving:
  * `search_web(query)` (`domains/web_tools.py`): Non-blocking `AsyncTavilyClient` (`search_depth="basic"`, `max_results=3`), deterministically capped at `TAVILY_MAX_TOKEN_BUDGET=2000` tokens via `tiktoken` (`ISS-015` removed intermediate LLM compression).
  * `calculate_execution_time(milliseconds)` (`domains/core_tools.py`): Pure millisecond formatter.
* **Local In-Process Tools (`app/mcp/local_tools.py`):**
  * `search_hotel_database(query, location?, min_stars?, max_price?)`: Embeds query directly and runs `container.hotel_store.hybrid_search_hotels(top_k=5)`.
* **Domain Registry (`app/mcp/tool_registry.py`):** Merges `get_mcp_tools() + LOCAL_TOOLS` and exposes `"travel": ["search_web", "search_hotel_database"]` to `travel_react_agent`.

---

## 12. Observability, Benchmarking & Automated Tests

### Prometheus, Grafana & Langfuse
* **Prometheus (`prometheus.yml`, `5s` scrape):** Scrapes `agent_api:8080/metrics`, `agent_grpc:8001/metrics`, `vllm-llm/metrics`, and `vllm-embedding/metrics` with native histograms enabled (`--web.enable-remote-write-receiver --enable-feature=native-histograms`).
* **3 Provisioned Grafana Dashboards (`grafana/dashboards/`, `http://localhost:3001`, `admin`/`admin`):**
  1. `agent_rag_dashboard.json` (20 panels): Active SSE/gRPC streams, cache hit rate, TTFT/E2E percentiles, per-node & LLM latencies, Hybrid RAG & embedding latency, tool metrics, safeguards.
  2. `k6_load_test_dashboard.json` (32 panels): VU ramp, RPS, error rates, latency by complexity tier, vLLM queues, RAG & token usage.
  3. `vllm_dashboard.json` (19 panels): KV cache %, prefix cache hit rate, running/waiting queues, preemptions, generation tok/s, TTFT/ITL/TPOT, embedding server metrics.
* **Langfuse (`docker-compose.tracing.yml`, `http://localhost:3000`):** Captures full LangChain/LangGraph traces and receives async quality scores from `ShadowEvalWorker`.

### Running Tests & Benchmarks
```bash
# 1. Agent Unit Tests (8 test suites, 31 tests: auth, crypto, routing, worker, ISS-023/024/025)
pytest tests/unit/ -v

# 2. Offline QA & Load Test Asset Validation (questions_db, proto sync, JS syntax, metrics exporter)
python load_tests/validate_test_assets.py

# 3. ES256 AI Receipt Verification
python test_grpc_receipt.py

# 4. vLLM Connectivity & Serving Benchmarks
python serving/vllm/test_connection.py
python serving/vllm/benchmarks/run_all.py

# 5. k6 Functional E2E & Performance Suites (11 profiles: smoke, stepup, soak, spike, stress_300..1000)
docker compose --profile loadtest run --rm -e K6_SCRIPT=functional_e2e_test.js k6_load_test
docker compose --profile perftest run --rm -e STAGE_PROFILE=stepup -e CACHE_MODE=unique k6_perf_test
docker compose --profile perftest run --rm -e STAGE_PROFILE=stepup -e CACHE_MODE=unique k6_grpc_perf_test

# 6. Export Unified 360° Prometheus + k6 Release Gate Report
python load_tests/export_system_metrics.py
```

---

## 13. Documentation Directory Index

| Document | Path | Description |
|---|---|---|
| **Full-Stack Architecture Spec** | [`../docs/architecture.md`](../docs/architecture.md) | End-to-end architecture covering Website (.NET 10), Agent hot-path, workers, and sequence diagrams. |
| **System Workflow Manifest** | [`workflow.md`](workflow.md) | Operational principles, tool directives, and anti-drift language rules injected into agent prompts. |
| **Service Ports & API Directory** | [`docs/guides/api_document.md`](docs/guides/api_document.md) | Host ports, URLs, endpoints, and default credentials for all Docker services. |
| **Metrics Tracking Reference** | [`docs/guides/metrics_tracking.md`](docs/guides/metrics_tracking.md) | Catalog of all 28 Prometheus counters, gauges, and histograms across 8 functional groups. |
| **Structured Output Design Guide** | [`docs/guides/structured_output_design_guide.md`](docs/guides/structured_output_design_guide.md) | Rationale for two-phase generation/extraction separation and cross-provider structured output handling. |
| **LLM Confusion Matrix Guide** | [`docs/guides/confusion_matrix_for_llm_systems.md`](docs/guides/confusion_matrix_for_llm_systems.md) | Quality control methodology for guardrail precision/recall and hallucination detection. |
| **vLLM vast.ai Deployment Guide** | [`docs/vast_setup_vllm.md`](docs/vast_setup_vllm.md) | Step-by-step co-located deployment of LLM + Embedding servers on 1× RTX 3090 (24GB VRAM). |
| **QA & k6 Test Specification (v2.0)** | [`load_tests/TEST_CASES.md`](load_tests/TEST_CASES.md) | 20 standardized functional, resilience, performance, and negative test cases with Go/No-Go SLAs. |
