# 🏗️ Kiến Trúc Hệ Thống: Travel Assistant System

> **Phiên bản tài liệu:** `2026-11-26`  
> **Nhánh đồng bộ:** `sprint-a/fast-safe-hotpath` (HEAD: `cefcf3a`)  
> **Phạm vi:** Toàn hệ thống Full-Stack (`website/` ASP.NET Core MVC .NET 10 + `agent/` Python Cognitive Agent Engine)  
> **Tài liệu liên quan:** [`ISSUE_TRACKER.md`](./ISSUE_TRACKER.md) · [`llm_evaluation_and_guardrails.md`](./evaluations/llm_evaluation_and_guardrails.md) · [`production_readiness_evaluation_151126.md`](./evaluations/production_readiness_evaluation_151126.md)

---

## 📋 Mục Lục

1. [Tổng quan hệ thống & Tech Stack](#1-tổng-quan-hệ-thống--tech-stack)
2. [Sơ đồ kiến trúc tổng thể (Full-Stack)](#2-sơ-đồ-kiến-trúc-tổng-thể-full-stack)
3. [Layer 1: Website Portal (`website/` — ASP.NET Core MVC .NET 10)](#3-layer-1-website-portal-website--aspnet-core-mvc-net-10)
4. [Layer 2: Agent Entry Points & Container Topology](#4-layer-2-agent-entry-points--container-topology)
5. [gRPC Layer (`protos/chat.proto` & `app/grpc_layer/`)](#5-grpc-layer-protoschatproto--appgrpc_layer)
6. [API Layer (`app/api/` — FastAPI)](#6-api-layer-appapi--fastapi)
7. [Bootstrap, Health Checks & DI Container (`app/bootstrap/`)](#7-bootstrap-health-checks--di-container-appbootstrap)
8. [LangGraph Workflow — Sprint A Fast & Safe Hot-Path (`app/graph/`)](#8-langgraph-workflow--sprint-a-fast--safe-hot-path-appgraph)
9. [Chi tiết từng Graph Node (`app/graph/nodes/`)](#9-chi-tiết-từng-graph-node-appgraphnodes)
10. [LLM Factory, `PrioritySemaphore` (SRPT) & Token Governance](#10-llm-factory-prioritysemaphore-srpt--token-governance)
11. [Services Layer (`app/services/`)](#11-services-layer-appservices)
12. [Background Workers & RabbitMQ Topology](#12-background-workers--rabbitmq-topology)
13. [Infrastructure, Retrieval & Interfaces](#13-infrastructure-retrieval--interfaces)
14. [MCP & Tool Layer (`app/mcp/`)](#14-mcp--tool-layer-appmcp)
15. [Security, Logging & Observability (`app/core/`)](#15-security-logging--observability-appcore)
16. [Execution Flows Chi Tiết (Sequence Diagrams)](#16-execution-flows-chi-tiết-sequence-diagrams)
17. [Hiệu năng, Bộ Kiểm Thử (`load_tests/`) & Lộ Trình Kiến Trúc Tiếp Theo](#17-hiệu-năng-bộ-kiểm-thử-load_tests--lộ-trình-kiến-trúc-tiếp-theo)
18. [Cây Thư Mục Chuẩn Hiện Tại](#18-cây-thư-mục-chuẩn-hiện-tại)

---

## 1. Tổng quan hệ thống & Tech Stack

**Travel Assistant System** là nền tảng đặt phòng/chuyến bay và trợ lý du lịch AI gồm 2 tầng tách biệt:
1. **User Portal (`website/`):** Ứng dụng web **ASP.NET Core MVC (.NET 10)** xử lý xác thực JWT cookie, SQL Server qua EF Core, thanh toán Stripe, tra cứu chuyến bay Amadeus API, và cầu nối chat thời gian thực qua **SignalR `ChatHub` → gRPC**.
2. **Cognitive Agent Engine (`agent/`):** Hệ thống Multi-Agent bất đồng bộ xây dựng bằng **Python + LangGraph**, phục vụ đồng thời qua **FastAPI HTTP SSE** (`8080`) và **gRPC Async Streaming** (`50051`), kết hợp **Hybrid RAG + Semantic Cache (Qdrant)**, **Redis Checkpointer**, **RabbitMQ Workers**, **MCP Tools**, và **Prometheus / Grafana / Langfuse**.

| Thành phần | Công nghệ & Phiên bản chính | Container / Host Port | Vai trò |
|---|---|---|---|
| **Website Portal** | ASP.NET Core MVC (`net10.0`), EF Core `10.0.9`, SignalR, `Stripe.net` `52.1.0` | `5000` / `5001` (dotnet) | Giao diện người dùng, Auth, Booking, Payment, SignalR ChatHub |
| **Agent HTTP API** | FastAPI `0.137.0`, Uvicorn `0.49.0`, APScheduler `3.11.2` | `booking_api_server` (`8080`) | REST + SSE `/api/chat/stream`, `/api/config/provider`, `/metrics` |
| **Agent gRPC Engine** | `grpcio` `1.81.1` (`grpc.aio`), `UserOwnershipInterceptor` | `booking_grpc_server` (`50051`, metrics `8002→8001`) | `AgentService.StreamChat` & `PollJobResult` cho SignalR & k6 |
| **Background Worker** | `aio-pika` `9.6.2`, `AsyncRedisSaver` | `booking_memory_worker` (`app.worker_main`) | 4 consumers: `fact_extraction_queue`, `hotel_sync_queue`, `eval.shadow`, `llm.requests` |
| **AI Orchestration** | `langgraph` `1.2.5`, `langchain-core` `1.4.7`, `langchain-openai` `1.2.0` | In-process | Đồ thị Sprint A (Hot-Path nhanh + Async Shadow Eval) |
| **Inference Serving** | **vLLM** (`Qwen/Qwen2.5-7B-Instruct-AWQ`, `Qwen3-Embedding-4B`) hoặc **9Router** | `18000` (LLM) & `8081` (Embed) / `20128` (9Router) | Suy luận phân tầng (Tier 1/2/3), `hermes` tool parser, prefix caching |
| **Vector DB** | **Qdrant** (`qdrant-client` `1.10.0`, `fastembed` `0.8.0` `Qdrant/bm25`) | `booking_qdrant_server` (`6333` HTTP, `6334` gRPC) | Hybrid Search (INT8 + BM25 + RRF), Semantic Cache, Long-term Memory |
| **Cache & Checkpoint** | **Redis Stack** (`redis` `5.2.1`, `langgraph-checkpoint-redis` `0.4.1`) | `booking_redis` (`6379`) | LangGraph thread state, `user_config:*`, `llm_result:*` |
| **Message Broker** | **RabbitMQ 3 Management** | `booking_rabbitmq` (`5672` AMQP, `15672` UI) | Hàng đợi bất đồng bộ kèm DLX/DLQ |
| **MCP Tools** | `mcp[cli]` `1.27.2` (`FastMCP`), `AsyncTavilyClient` (`tavily-python` `0.7.26`) | Subprocess `stdio` + Local `@tool` | `search_web` (Tavily basic, `max_results=3`) & `search_hotel_database` |
| **Observability** | **Prometheus `v2.51.0`**, **Grafana `10.4.1`**, **Langfuse `4.7.1`** | `9090` (Prom), `3001` (Grafana), `3000` (Langfuse) | Metrics 8 nhóm, Native Histograms, Dashboards, Trace & Eval Scores |

---

## 2. Sơ đồ kiến trúc tổng thể (Full-Stack)

```mermaid
flowchart TD
    USER["User Browser / External Client"] -->|HTTP / WebSockets SignalR| WEB
    USER -->|Direct HTTP SSE :8080| API

    subgraph WEB_LAYER["Layer 1: Website Portal (ASP.NET Core MVC .NET 10)"]
        WEB["MVC Controllers & Razor Views\n(Account, Hotel, Flight, Booking, Payment, Profile)"]
        MW["Middleware Pipeline\n(CorrelationId, GlobalException, JwtMiddleware)"]
        WSVC["Domain Services\n(AuthService, HotelService, BookingService, AmadeusService, Stripe)"]
        HUB["SignalR ChatHub\n(/chatHub, Grpc.Net.Client)"]
        SQL[("SQL Server\nAppDbContext EF Core")]
        WEB --> MW --> WSVC --> SQL
        WEB --> HUB
    end

    HUB -->|HTTP/2 gRPC :50051| GRPC

    subgraph AGENT_ENTRY["Layer 2: Cognitive Agent Entry Points (Docker Compose)"]
        API["agent_api (FastAPI :8080)\n/api/chat/stream, /api/config/provider, /metrics\n+ APScheduler (24h Qdrant Pruning)"]
        GRPC["agent_grpc (grpc.aio :50051, metrics :8001)\nUserOwnershipInterceptor + ISS-014 Cancel Callback"]
        SVC["ChatStreamService\n(app/services/streaming/chat_stream_service.py)"]
        API --> SVC
        GRPC --> SVC
    end

    SVC -->|"1. Lookup (cosine >= 0.92 + Jaccard)"| SCACHE[("Qdrant Semantic Cache\nsemantic_cache[_vllm]")]
    SVC -->|"2. Cache Miss: Hot-Path Graph"| GRAPH["LangGraph Sprint A Hot-Path\ninput_guardrail → planner/direct_init → travel_react_agent\n→ finding_extractor → output_guardrail → task_manager → final_synthesizer"]
    SVC -->|"3. Option C (USE_LLM_QUEUE=True)"| LLMQ["RabbitMQ llm.requests\n(x-max-priority=3, flag currently False)"]

    GRAPH -->|"PrioritySemaphore SRPT (heapq)"| LLM["LLM Provider\nvLLM (Qwen2.5-7B-AWQ :18000)\nor 9Router (:20128)"]
    GRAPH -->|"Local @tool"| QHOTEL[("Qdrant Hotel Store\nhotels_collection[_vllm]")]
    GRAPH -->|"Stdio MCP (HS256 JWT)"| MCP["FastMCP Subprocess\nAsyncTavilyClient (search_web)"]
    GRAPH -->|"Checkpointer (non-anon)"| REDIS[("Redis :6379\nAsyncRedisSaver, Jobs, Configs")]

    SVC -->|"Async Memory Task (non-anon)"| MQ["RabbitMQ Broker (:5672)"]
    GRAPH -->|"5% Sampling (ISS-017)"| MQ

    subgraph WORKERS["Background Worker Container (app/worker_main.py)"]
        W1["Memory Extraction\n(fact_extraction_queue)"]
        W2["Hotel Sync\n(hotel_sync_queue)"]
        W3["ShadowEvalWorker\n(eval.shadow: fact_checker + evaluator_agent)"]
        W4["LLMWorker\n(llm.requests → Redis job_result_store)"]
    end

    MQ --> W1 & W2 & W3 & W4
    W1 -->|"Embed + Upsert"| QMEM[("Qdrant Memory\nlong_term_memory[_vllm]")]
    W2 -->|"Embed + Upsert/Delete"| QHOTEL
    W3 -->|"Async LLM Eval"| LLM
    W3 -->|"Quality Scores"| LF["Langfuse (:3000)"]

    AGENT_ENTRY -.->|"/metrics scrape (5s)"| PROM["Prometheus (:9090)"]
    LLM -.->|"/metrics scrape (5s)"| PROM
    PROM --> GRAF["Grafana (:3001)"]
```

---

## 3. Layer 1: Website Portal (`website/` — ASP.NET Core MVC .NET 10)

Khởi tạo trong [`website/Program.cs`](../website/Program.cs) với project [`Booking.Web.csproj`](../website/Booking.Web.csproj):

| Nhóm Thành Phần | File Tiêu Biểu | Chi Tiết Triển Khai |
|---|---|---|
| **Pipeline & Middleware** | [`Program.cs`](../website/Program.cs), [`CorrelationIdMiddleware.cs`](../website/Middleware/CorrelationIdMiddleware.cs), [`GlobalExceptionMiddleware.cs`](../website/Middleware/GlobalExceptionMiddleware.cs), [`JwtMiddleware.cs`](../website/Middleware/JwtMiddleware.cs) | Sinh/chuyển tiếp header `X-Correlation-ID`; bắt ngoại lệ toàn cục (trả JSON cho `/api/*`, redirect `/Home/Error` cho MVC); đọc cookie `jwtToken` chèn vào header `Authorization: Bearer ...` trước `UseAuthentication()` / `UseAuthorization()`. |
| **Auth & Profile** | [`AccountController.cs`](../website/Controllers/AccountController.cs), [`UserProfileController.cs`](../website/Controllers/UserProfileController.cs), [`AuthService.cs`](../website/Services/AuthService.cs) | Đăng nhập/đăng ký qua JWT Bearer + Refresh Token (`HttpOnly`, `Secure`, `SameSite=Lax`); cập nhật hồ sơ (`POST /api/user/update-info`) và lịch sử đặt phòng (`POST /api/booking/cancel/{id}`). |
| **Hotels & Flights** | [`HotelController.cs`](../website/Controllers/HotelController.cs), [`HotelService.cs`](../website/Services/HotelService.cs), [`FlightController.cs`](../website/Controllers/FlightController.cs), [`AmadeusService.cs`](../website/Services/AmadeusService.cs) | Tìm khách sạn qua SQL Server (`POST /api/hotel/search`) với lọc địa điểm, occupancy, star rating, price, pagination; tìm chuyến bay qua Amadeus API (`POST /api/flight/search`). |
| **Booking & Payment** | [`BookingController.cs`](../website/Controllers/BookingController.cs), [`PaymentController.cs`](../website/Controllers/PaymentController.cs), [`BookingService.cs`](../website/Services/BookingService.cs) | Checkout qua **Stripe** (`Stripe.net` `52.1.0`, `POST /api/payment/create-checkout-session`), xác nhận thanh toán idempotent tại `Booking/Success`. |
| **AI Chat Bridge** | [`ChatHub.cs`](../website/Hubs/ChatHub.cs), [`website/Protos/chat.proto`](../website/Protos/chat.proto) | `[Authorize]` SignalR Hub (`/chatHub`). `SendMessage(message)` lấy `userId` từ claims, `sessionId = Context.ConnectionId`, gán metadata `x-correlation-id`, `x-user-id`, `authorization: Bearer <jwt>`, gọi `_agentClient.StreamChat(...)` (`http://localhost:50051`) và đẩy từng chunk qua `ReceiveMessageChunk` / `ReceiveStreamComplete`. |

> **Lưu ý đồng bộ Proto:** [`website/Protos/chat.proto`](../website/Protos/chat.proto) hiện chỉ khai báo `rpc StreamChat`, trong khi [`agent/protos/chat.proto`](../agent/protos/chat.proto) và [`agent/load_tests/chat.proto`](../agent/load_tests/chat.proto) đã có thêm `UpdateProviderConfig` và `PollJobResult` (cho Option C).

---

## 4. Layer 2: Agent Entry Points & Container Topology

### 4.1. Entry Points (`agent/app/`)

| Entry Point | File | Vai trò & Cơ chế Vận hành |
|---|---|---|
| **FastAPI HTTP & SSE** | [`app/main.py`](../agent/app/main.py) | Khởi tạo `FastAPI(version="2.0.0", lifespan=lifespan)`. Lúc boot gọi `startup()`, bật `AsyncIOScheduler` chạy `run_pruning_policy` mỗi `24h`, expose `GET /metrics` cho Prometheus, và mount `build_master_router()` dưới prefix `/api`. Lúc tắt đóng scheduler, `mcp_manager.shutdown()` và `shutdown()`. |
| **gRPC Async Server** | [`app/grpc_server.py`](../agent/app/grpc_server.py) | Mở HTTP Prometheus metrics exporter trên port `8001` (ánh xạ host `8002`), chạy `startup()`, khởi tạo `grpc.aio.server(interceptors=[UserOwnershipInterceptor()])` trên `[::]:50051` (hỗ trợ TLS/mTLS nếu `GRPC_TLS_ENABLED=True`). `AgentServiceServicer` phục vụ `StreamChat` (giới hạn `8000` ký tự, gắn **ISS-014 cancel callback** `context.add_done_callback(_on_client_disconnect)` hủy coroutine tức thì khi client ngắt, đếm `GRPC_ACTIVE_STREAMS`) và `PollJobResult` (Option C). |
| **Background Workers** | [`app/worker_main.py`](../agent/app/worker_main.py) | Chạy `startup()`, kết nối `aio_pika.connect_robust` với `prefetch_count=1` cho `fact_extraction_queue` và `hotel_sync_queue`, đồng thời khởi chạy `asyncio.create_task(run_shadow_eval_worker())` (`eval.shadow`) và `asyncio.create_task(run_llm_worker(_llm_redis))` (`llm.requests`). |

### 4.2. Docker Compose Topology ([`agent/docker-compose.yml`](../agent/docker-compose.yml))

* **Core Stack:** `redis_cache`, `rabbitmq_broker`, `qdrant_server`, `agent_api` (`8080`), `agent_grpc` (`50051`, `8002:8001`), `memory_worker`, `prometheus` (`9090`), `grafana` (`3001:3000`).
* **Env đồng bộ từ `15/11/2026` (`cefcf3a`):** Cả `agent_api` và `agent_grpc` mặc định `LLM_PROVIDER=vllm`, `VLLM_BASE_URL=http://host.docker.internal:18000/v1`, `VLLM_EMBEDDING_BASE_URL=http://host.docker.internal:8081/v1`, `VLLM_MODEL=Qwen/Qwen2.5-7B-Instruct-AWQ`, `VLLM_EMBEDDING_MODEL=Qwen/Qwen3-Embedding-4B`, `VLLM_MAX_CONTEXT_TOKENS=8192`.
* **Optional Compose Files & Profiles:**
  * [`docker-compose.9router.yml`](../agent/docker-compose.9router.yml): Chạy `booking_9router` trên port `20128`.
  * [`docker-compose.tracing.yml`](../agent/docker-compose.tracing.yml): Chạy `langfuse_server` (`3000`) + `langfuse_db` (`5432`).
  * [`docker-compose.studio.yml`](../agent/docker-compose.studio.yml): Chạy `booking_langgraph_studio` (`8123`) với [`langgraph.json`](../agent/langgraph.json) (`create_agent_graph`).
  * **k6 Profiles:** `--profile perftest` (`k6_perf_test`, `k6_grpc_perf_test`) và `--profile loadtest` (`k6_load_test`).

---

## 5. gRPC Layer (`protos/chat.proto` & `app/grpc_layer/`)

### 5.1. Contract [`agent/protos/chat.proto`](../agent/protos/chat.proto)

```protobuf
service AgentService {
  rpc StreamChat (ChatRequest) returns (stream ChatResponse);
  rpc UpdateProviderConfig (ProviderConfigRequest) returns (ProviderConfigResponse);
  rpc PollJobResult (PollJobRequest) returns (stream ChatResponse);
}
```

* **`StreamChat`:** Server-streaming (`ChatRequest{user_id, session_id, prompt}` → `stream ChatResponse{chunk, receipt}`), trong đó `Receipt{session_id, timestamp, response_hash, signature, key_id}` được gửi ở frame cuối cùng của luồng Cache-Miss.
* **`PollJobResult`:** Server-streaming (`PollJobRequest{job_id, user_id}` → `stream ChatResponse`) thăm dò Redis `llm_result:{job_id}` mỗi `500ms` tối đa `120s` khi bật Option C.
* **`UpdateProviderConfig`:** Khai báo trong `.proto` cho cấu hình provider theo user nhưng chưa cài đặt handler trong `AgentServiceServicer` (hiện được phục vụ qua HTTP `POST /api/config/provider`).

### 5.2. Xác thực [`app/grpc_layer/auth_interceptor.py`](../agent/app/grpc_layer/auth_interceptor.py)

`UserOwnershipInterceptor` (gRPC `ServerInterceptor`) kiểm tra metadata theo thứ tự:
1. Header `x-user-id` (trusted gateway header, ví dụ từ SignalR `ChatHub` hoặc k6).
2. Hoặc `authorization: Bearer <JWT>` → xác thực HS256 bằng `settings.mcp.jwt_secret`, trích xuất `sub`, `nameid`, hoặc claim `nameidentifier`.
3. Nếu không có danh tính hợp lệ → trả `StatusCode.UNAUTHENTICATED` cho tất cả RPC handler types.

---

## 6. API Layer (`app/api/` — FastAPI)

* [`app/api/router_registry.py`](../agent/app/api/router_registry.py): `build_master_router()` tự động quét mọi module trong `app/api/routes/` và gắn `router` dưới prefix `/api`.
* [`app/api/auth.py`](../agent/app/api/auth.py): `get_authenticated_user_id()` đọc header `X-User-Id` (thiếu → `HTTP 401`).
* [`app/api/routes/chat.py`](../agent/app/api/routes/chat.py):
  * `POST /api/chat/stream`: `ChatRequest(user_id: 1..128, session_id: 1..128, prompt: <=8000)`. Kiểm tra ownership (`request.user_id != authenticated_user_id` → `HTTP 403`), tăng/giảm `SSE_ACTIVE_STREAMS`, cập nhật `SSE_DISCONNECT_TOTAL` (`completed` / `abrupt_client_disconnect`), trả `StreamingResponse(..., media_type="text/event-stream")` với 3 dạng sự kiện `data: <chunk>\n\n`, `data: <receipt_json>\n\n`, `data: [ERROR] <msg>\n\n`.
* [`app/api/routes/config.py`](../agent/app/api/routes/config.py):
  * `POST /api/config/provider`: Cho phép user cấu hình `llm_provider` (`openai|gemini|claude|llama|deepseek`) kèm `api_key` (được mã hóa AES-256-GCM qua `encrypt_value()`) hoặc chọn `default`, lưu Redis key `user_config:{user_id}` TTL `86400s`.
* [`app/api/routes/vision_demo.py`](../agent/app/api/routes/vision_demo.py): Stub endpoints `POST /api/vision/analyze` và `POST /api/vision/detection` cho mở rộng đa phương thức tương lai.
* [`app/api/deps.py`](../agent/app/api/deps.py): `get_agent_graph()` yield graph biên dịch cùng `AsyncRedisSaver`.

---

## 7. Bootstrap, Health Checks & DI Container (`app/bootstrap/`)

* [`startup.py`](../agent/app/bootstrap/startup.py): `startup()` tuần tự chạy `ping_redis()` → `ping_llm_provider()` → `container.initialize()` → `mcp_manager.initialize_all_servers()` → `workflow.build_workflow(tools)`.
* [`health.py`](../agent/app/bootstrap/health.py): `ping_llm_provider()` ping `/health` của vLLM hoặc 9Router (timeout 5s, cảnh báo graceful nếu chưa sẵn sàng); `ping_redis()` kiểm tra kết nối Redis lúc boot.
* [`container.py`](../agent/app/bootstrap/container.py): Singleton `Container` (bảo vệ bằng `asyncio.Lock`) khởi tạo:
  * `redis_client`, `embedding_provider` (`Qwen/Qwen3-Embedding-4B` 2560d khi `vllm` hoặc `text-embedding-3-small` 1536d khi `nine_router`),
  * `vector_store` (`QdrantVectorStore`), `memory_store` (`QdrantMemoryStore`), `hotel_store` (`QdrantHotelStore`),
  * `semantic_cache` (`QdrantSemanticCache` gắn `model_version` tự động vô hiệu hóa cache khi đổi LLM),
  * `memory_service`, `extractor` (`FactExtractor`), `memory_worker`, `hybrid_search` (`HybridRetriever`).
  * `_resolve_active_collections()` tự động tách cặp collection `vllm` (`long_term_memory_vllm`, `hotels_collection_vllm`) và `nine_router` (`long_term_memory`, `hotels_collection`) để tránh xung đột số chiều vector.

---

## 8. LangGraph Workflow — Sprint A Fast & Safe Hot-Path (`app/graph/`)

Từ Sprint A (`011c729` → `36c46ed` → `cefcf3a`), **toàn bộ bước LLM kiểm duyệt đồng bộ (`fact_checker` + `evaluator_agent` + rework loop)** đã được gỡ khỏi đường nóng để giảm 10–22s độ trễ và mở khóa khả năng streaming. Thay vào đó, hot-path chỉ giữ **`node_output_guardrail` (`<5ms` regex, tối đa 1 re-ask)** còn việc đánh giá chất lượng sâu chạy nền bất đồng bộ qua RabbitMQ queue `eval.shadow`.

### 8.1. Sơ đồ Luồng Thực Thi Đồ Thị ([`app/graph/workflow.py`](../agent/app/graph/workflow.py))

```mermaid
flowchart TD
    START(["User Query (Cache Miss)"]) --> IG["input_guardrail\n(Tier 1 Structured LLM + A/B MD5 Hash)"]

    IG -->|"is_in_domain = False"| OOD["out_of_domain\n(Static Polite Decline)"]
    IG -->|"intent_confidence < 0.70"| CA["clarification_agent\n(Tier 1 LLM)"]
    IG -->|"intent = system_navigation_faq"| SA["support_agent\n(Tier 1 LLM, No Tools)"]
    IG -->|"complexity = low"| DEI["direct_executor_init\n(0 LLM, 1 synthetic task)"]
    IG -->|"complexity = medium / high"| PL["planner\n(Tier 2 Structured LLM, hard cap <= 4 tasks)"]

    OOD --> END_NODE(["END / Stream Final"])
    SA --> END_NODE
    CA --> END_NODE

    DEI --> REACT
    PL --> REACT["travel_react_agent\n(Tier 2 LLM + bound travel tools)"]

    REACT --> HOOKS{{"evaluate_tool_hooks\n1. No tool_calls -> finding_extractor\n2. iter >= 8 -> finding_extractor\n3. tool_calls >= 10 -> finding_extractor\n4. MD5 duplicate -> finding_extractor\n5. Valid -> action_tracker"}}
    HOOKS -->|"execute_tools"| AT["action_tracker\n(Append MD5 hash + tool_call_count)"]
    AT --> TOOLS["tools (LangChain ToolNode)\nsearch_hotel_database | search_web"]
    TOOLS --> REACT

    HOOKS -->|"finding_extractor"| FE["finding_extractor\n(Tier 1 Structured LLM -> summary + findings)\n+ 5% Async Publish -> eval.shadow"]
    FE --> OG["output_guardrail\n(regex <5ms or classifier, cap reask_count=1)"]

    OG -->|"reask (guardrail_passed=False)"| REACT
    OG -->|"pass (guardrail_passed=True)"| TM["task_manager\n(Mark completed, Context Sandboxing,\nISS-016/022 Reset State)"]

    TM -->|"current_task_id != None"| REACT
    TM -->|"current_task_id == None"| FS["final_synthesizer\n(Tier 2 Streaming + AI Disclaimer)"]
    FS --> END_NODE
```

### 8.2. `AgentState`, Schemas & Utilities

* [`app/graph/state.py`](../agent/app/graph/state.py): TypedDict `AgentState` gồm lịch sử `messages` (`add_messages`), thông tin định tuyến (`is_in_domain`, `intent_category`, `complexity`, `objective`, `detected_language`, `intent_confidence`, `ambiguity_reason`), token governance (`tier1_*`, `tier2_*`, `estimated_cost_usd`), task queue (`tasks`, `current_task_id`), safeguards (`iteration_count`, `tool_call_count`, `action_history`), output guardrail (`guardrail_passed`, `reask_count`), extraction (`raw_executor_output`, `extracted_findings`), A/B testing (`model_variant`), và evaluation bridge (`tool_quality_score`, `evidence_quality_score`, `citation_quality_score`, `freshness_score`, `langfuse_trace_id`). Trường `rework_count`, `needs_rework`, `forced_accept` đã được loại bỏ khỏi `AgentState`.
* [`app/graph/schemas.py`](../agent/app/graph/schemas.py):
  * `InputGuardrailOutput`: `is_in_domain`, `intent_category` (`Literal["hotel_booking", "travel_faq", "itinerary_planning", "system_navigation_faq", "out_of_domain", "ambiguous"]`), `complexity`, `objective`, `detected_language`, `rationale`, `confidence`, `ambiguity_reason`. *(Lưu ý: `flight_booking` hiện có trong `workflow.md` nhưng chưa bổ sung vào `Literal` này — xem `ISS-006`).*
  * `PlannerOutput` (`tasks: List[TaskItem]`), `ExecutorOutput` (`result_summary`, `findings: List[Finding]`), `EvaluatorOutput`, `FactCheckResult` (`is_consistent: Optional[bool]`, `consistency_score: Optional[float]`, `verification_status`).
* [`app/graph/utils.py`](../agent/app/graph/utils.py): `update_token_usage()` (ghi Prometheus + log `[TOKEN_AUDIT]`), `prune_messages_by_token_limit()` (ghim cố định `SystemMessage` + `HumanMessage` đầu tiên và dọn `ToolMessage` mồ côi), `_build_task_context()`, `load_agent_manifest_instructions()` (cache `workflow.md`).

---

## 9. Chi tiết từng Graph Node (`app/graph/nodes/`)

| Module | Node Function | Tier & Max Tokens | Trách nhiệm & Cơ chế Chi tiết |
|---|---|---|---|
| [`guardrail.py`](../agent/app/graph/nodes/guardrail.py) | `node_input_guardrail` | Tier 1 (`500`) | Phân loại intent, domain, độ phức tạp (`low/medium/high`), ngôn ngữ và confidence. Gán `model_variant` deterministic theo `MD5(session_id) % 100 < 10` (10% `model_b`, 90% `model_a`). Fallback an toàn về `travel_faq`/`low` nếu parse lỗi. |
| [`planner.py`](../agent/app/graph/nodes/planner.py) | `node_planner_agent` | Tier 2 (`600`) | Chia nhỏ yêu cầu thành 2–4 sub-tasks có hard-cap **`plan.tasks[:4]`** (`ISS-012`), kèm rule chống trôi tiếng Trung. Fallback 1 task nếu parse lỗi. |
| [`planner.py`](../agent/app/graph/nodes/planner.py) | `node_direct_executor_init` | Code (`0` LLM) | Khởi tạo nhanh 1 task tổng hợp cho nhánh `complexity == "low"`. |
| [`executor.py`](../agent/app/graph/nodes/executor.py) | `node_travel_react_agent` | Tier 2 (`1200`) | ReAct Agent sinh Markdown tự do với bound tools miền `"travel"`. Áp `_sanitize_orphaned_tool_calls()`, cắt context còn `max_context_tokens - 1200 - 900`, inject `COMPACT_AGENT_REMINDER` từ **iteration 1** (`ISS-016`) để giảm truncation, và giữ nguyên `CRITICAL LANGUAGE RULE`. |
| [`executor.py`](../agent/app/graph/nodes/executor.py) | `node_support_agent` | Tier 1 (`500`) | Trả lời hướng dẫn sử dụng website, **cố ý không bind tools** (chống gọi nhầm web search) và cấm tiết lộ kiến trúc backend/DB/bảo mật. |
| [`executor.py`](../agent/app/graph/nodes/executor.py) | `node_clarification_agent` | Tier 1 (`200`) | Sinh 1 câu hỏi làm rõ ngắn gọn với 2–3 lựa chọn khi `intent_confidence < 0.70`. |
| [`extractor.py`](../agent/app/graph/nodes/extractor.py) | `node_finding_extractor` | Tier 1 (`800`) | Tách dữ liệu cấu trúc `ExecutorOutput` (`result_summary`, `findings`) từ câu trả lời tự do của executor. Lấy mẫu ngẫu nhiên **`_SHADOW_EVAL_SAMPLE_RATE = 0.05` (5%)** (`ISS-017`) để bắn `publish_shadow_eval()` qua `asyncio.create_task()` lên RabbitMQ `eval.shadow`. |
| [`output_guardrail.py`](../agent/app/graph/nodes/output_guardrail.py) | `node_output_guardrail` | Code / Classifier | Strategy Pattern theo `GUARDRAIL_MODE`: `regex` (mặc định `<5ms`: độ dài `50..6000`, chặn `_TOXIC_PATTERNS`, kiểm tra `_TRAVEL_KEYWORDS` đã mở rộng cho ẩm thực/địa danh/phương tiện/thời tiết theo `ISS-016`) hoặc `classifier` (Guardrails AI). Nếu fail, cho phép tối đa **`reask_count = 1`** rồi cho qua để chống lặp vô hạn. |
| [`synthesizer.py`](../agent/app/graph/nodes/synthesizer.py) | `node_task_manager` | Code (`0` LLM) | Lưu `result` & `findings` vào task hiện tại, chọn task `pending` tiếp theo. Thực hiện **Context Sandboxing** (`RemoveMessage` các message trung gian sau `HumanMessage` cuối) và **reset đầy đủ** `iteration_count`, `tool_call_count`, `action_history: []`, `reask_count: 0`, `guardrail_passed: True`, `raw_executor_output: None`, `extracted_findings: []` (`ISS-016`, `ISS-022`). |
| [`synthesizer.py`](../agent/app/graph/nodes/synthesizer.py) | `node_final_synthesizer` | Tier 2 (`1536`) | Tổng hợp toàn bộ kết quả & findings (đánh dấu claim `confidence < 0.5` là `Unverified`), gỡ markdown code fence bao ngoài, đính kèm footer disclaimer AI, và ghi Prometheus metrics theo complexity. |
| [`evaluator.py`](../agent/app/graph/nodes/evaluator.py) | `node_fact_checker`, `node_evaluator_agent` | Tier 1 (`1000`) & Tier 2 (`400`) | **Không nằm trong hot-path.** Chỉ được [`shadow_eval_worker.py`](../agent/app/services/background_tasks/shadow_eval_worker.py) gọi bất đồng bộ. Gồm `_run_deterministic_checks()` (kiểm tra giá `<=0`, ngày quá khứ `<1ms`), LLM consistency check (`FactCheckResult`), và chấm 4 chiều rubric (`_SCORING_RUBRIC`). |

---

## 10. LLM Factory, `PrioritySemaphore` (SRPT) & Token Governance

### 10.1. Multi-Level Caching & Invocation ([`app/graph/config.py`](../agent/app/graph/config.py))

* **3 lớp cache in-memory:** `_LLM_INSTANCE_CACHE`, `_STRUCTURED_LLM_CACHE`, `_BOUND_LLM_CACHE` đều băm theo `(provider, model_name, api_key_hash, settings_fingerprint)` (`_get_settings_fingerprint()`) giúp đổi cấu hình an toàn và cách ly key giữa các tenant.
* **vLLM Compatibility:** Tự động truyền `extra_body={"reasoning_effort": "none"}` (fix `BUG-003` content rỗng) và `streaming=True, stream_usage=True` (`ISS-017` khôi phục token telemetry khi stream).
* **Retry & Truncation Audit:** `invoke_llm_with_limit()` bọc Tenacity (`stop_after_attempt(4)`, exponential backoff `5..60s` cho `httpx.HTTPStatusError`), theo dõi `finish_reason in ("length", "max_tokens")` ghi nhận `NODE_TRUNCATION_TOTAL`, và đo `LLM_CALL_DURATION_SECONDS`.

### 10.2. `PrioritySemaphore` SRPT ([`app/core/concurrency.py`](../agent/app/core/concurrency.py))

Thay thế `asyncio.Semaphore` (FIFO — nguyên nhân gây **Breadth-First Starvation** ở Vòng 2 khi 1,010 luồng kẹt ngang hàng) bằng `PrioritySemaphore` dùng min-heap `heapq` theo thuật toán **Shortest Remaining Processing Time (SRPT)**:

| Priority (nhỏ = ưu tiên cao) | Nodes / Workers | Ý nghĩa |
|---:|---|---|
| **`0`** | `final_synthesizer` | Luồng sắp hoàn tất — được cấp slot GPU đầu tiên để stream trả user và giải phóng RAM/stream |
| **`1`** | `finding_extractor`, `output_guardrail`, `travel_react_agent` (`task_index > 1`) | Sub-task sâu hoặc bước trích xuất/kiểm tra trước tổng hợp |
| **`2`** | `travel_react_agent` (`task_index <= 1`) | Thực thi ReAct các task đầu |
| **`3`** | `planner_agent`, `support_agent`, `clarification_agent` | Lập kế hoạch hoặc nhánh FAQ/làm rõ |
| **`4`** | `input_guardrail` | Request mới vào cửa đồ thị |
| **`5`** | `shadow_eval_worker`, `fact_extractor_worker` | Tác vụ chạy nền — không tranh chấp GPU khi có user thật chờ |

* **Giới hạn đồng thời theo provider (`_CONCURRENCY`):** `vllm` (`tier1=24, tier2=24`), `nine_router` (`tier1=8, tier2=8`), `claude` (`tier1=4, tier2=2`).
* *(Ghi chú triển khai hiện tại: `executor.py` gọi `invoke_llm_with_limit` chưa truyền `task_index` nên mặc định `task_index=0`, ưu tiên `travel_react_agent` đang ở mức `2` trừ khi bổ sung tham số `task_index` ở pha tiếp theo).*

### 10.3. Settings & Cost Model ([`app/core/settings.py`](../agent/app/core/settings.py), [`app/core/cost_model.py`](../agent/app/core/cost_model.py))

* **`NodeTokenLimits`:** `input_guardrail=500`, `support_agent=500`, `planner_agent=600`, `travel_react_agent=1200`, `finding_extractor=800`, `fact_checker=1000`, `evaluator_agent=400`, `final_synthesizer=1536`, `clarification_agent=200`.
* **`VllmSettings`:** `max_context_tokens=8192`, `max_completion_tokens=1024`, `tier1/2/3_fast/balanced/reasoning_model` (fallback về `VLLM_MODEL` nếu bỏ trống).
* **Feature Flags:** `guardrail_mode="regex"` (`regex | classifier`), `use_llm_queue=False` (cờ bật Option C RabbitMQ priority queue).
* **`cost_model.py`:** Bảng giá USD/1M tokens cho OpenAI (`gpt-4o-mini`, `gpt-4o`, `o1-mini`, `o1`), Anthropic (`claude-3-5-*`, `claude-3-opus`), và `vllm` (`$0.00` self-hosted).

---

## 11. Services Layer (`app/services/`)

* **[`ChatStreamService`](../agent/app/services/streaming/chat_stream_service.py):**
  1. Kiểm tra `container.semantic_cache.get(prompt)`. Nếu **HIT**: ghi `AGENT_TTFT_SECONDS(cache_status="hit")`, `yield ("chunk", cached_reply)` và kết thúc ngay (không qua LangGraph, không phát receipt).
  2. Nếu **MISS**: khởi tạo `initial_state` + `trace_config` (`recursion_limit=100`, gán tag `experiment.variant`, bật Langfuse/LangSmith callbacks khi `source == "http"`).
  3. Phân nhánh:
     * `settings.use_llm_queue == True` (**Option C**): đẩy job vào `llm.requests` (priority `1` cho `anon_`, `2` cho user đăng nhập), `yield ("queued", ...)`, rồi long-poll `wait_for_job()` trên Redis tối đa `120s`.
     * `settings.use_llm_queue == False` (**Mặc định hiện hành**): nếu `user_id.startswith("anon_")` biên dịch graph stateless (bỏ qua Redis checkpointer & MemoryWorker để không làm phình bộ nhớ khi load test); ngược lại dùng `AsyncRedisSaver` (`thread_id = f"{user_id}_{session_id}"`).
  4. Stream token chỉ từ 4 node trả lời cuối: `["final_synthesizer", "out_of_domain", "support_agent", "clarification_agent"]`, đồng thời đo duration các node/tool trong `_TRACKED_NODES`.
  5. Kết thúc: nếu không phải `anon_` → đẩy `publish_extraction_task()` vào RabbitMQ; ghi `container.semantic_cache.set(prompt, ai_full_response_text)`; ký biên lai ECDSA `generate_receipt()` → `yield ("receipt", receipt)`; và fire-and-forget `_emit_quality_scores_to_langfuse()`.
* **[`job_result_store.py`](../agent/app/services/job_result_store.py):** Lưu trạng thái và kết quả Option C trên Redis (`llm_status:{job_id}`, `llm_result:{job_id}`, TTL `300s`).
* **[`MemoryService`](../agent/app/services/memory_management/memory_service.py) & [`MemoryWorker`](../agent/app/services/memory_management/memory_worker.py) & [`FactExtractor`](../agent/app/services/llm/fact_extractor.py):** Trích xuất 4 tin nhắn human/ai cuối cùng thành `LongTermFacts` (`user_preference`, `verified_knowledge`, `system_constraint`) có fallback JSON thủ công cho model nhỏ (`3B/7B/mini`) rồi lưu vào Qdrant.
* **[`query_transformer.py`](../agent/app/services/llm/query_transformer.py):** Hỗ trợ viết lại câu truy vấn tìm kiếm bằng Tier-1 LLM (đã được gỡ khỏi `search_web` và `search_hotel_database` ở `ISS-015` để tránh lặp 612 LLM calls và dịch sai tên riêng tiếng Việt).

---

## 12. Background Workers & RabbitMQ Topology

Toàn bộ tác vụ chạy nền nằm trong tiến trình [`app/worker_main.py`](../agent/app/worker_main.py) (container `booking_memory_worker`):

| Queue | Exchange / DLQ | Publisher | Consumer | Mục đích & Chính sách |
|---|---|---|---|---|
| `fact_extraction_queue` | `dlx_memory_exchange` → `fact_extraction_dlq` | `chat_stream_service.py` (user không phải `anon_`) | `worker_main.process_message` | Đọc state từ `AsyncRedisSaver` → `MemoryWorker` trích xuất facts → upsert Qdrant `long_term_memory[_vllm]`. |
| `hotel_sync_queue` | `dlx_hotel_exchange` → `hotel_sync_dlq` | Hệ thống Website / Sync ngoài | `hotel_sync_handler.process_hotel_sync_message` | Nhận sự kiện `Create`/`Update`/`Delete`, dựng văn bản template (không dùng LLM), embed + upsert/xóa trong `hotels_collection[_vllm]`. |
| `eval.shadow` | `dlx_eval_shadow_exchange` → `eval_shadow_dlq` | `node_finding_extractor` (**5% sampling**, bỏ qua `complexity=low`) | `shadow_eval_worker.run_shadow_eval_worker` | Chạy bất đồng bộ `node_fact_checker` + `node_evaluator_agent` ngoài hot-path; có hook `_should_sample_for_ragas()` (5%) chuẩn bị cho Sprint B. |
| `llm.requests` *(Option C)* | `dlx_llm_exchange` → `llm_requests_dlq` (`x-max-priority=3`) | `llm_queue_publisher.enqueue_llm_request` (khi `USE_LLM_QUEUE=True`) | `llm_worker.run_llm_worker` (`prefetch=tier2`) | Xử lý LLM job theo mức ưu tiên `1/2/3` và ghi kết quả vào Redis `llm_result:{job_id}`. |

Ngoài ra, [`pruning_policy.py`](../agent/app/services/background_tasks/pruning_policy.py) chạy định kỳ `24h` trong scheduler của `agent_api` để dọn vector nhàn rỗi (`> 86400s` và `score_importance < 0.4`) trên `travel` và `semantic_cache`.

---

## 13. Infrastructure, Retrieval & Interfaces

### 13.1. Interfaces ([`app/interfaces/`](../agent/app/interfaces/))
Các lớp trừu tượng ABC chuẩn hóa Dependency Inversion: `VectorStore` (`IVector_store.py`), `MemoryStore` (`IMemory_store.py`), `SemanticCache` (`ISemantic_cache.py`), `EmbeddingProvider` (`IEmbedding_provider.py`), `Retriever` (`IRetriever.py`).

### 13.2. Qdrant Stores & Retrieval
* [`QdrantVectorStore`](../agent/app/infrastructure/qdrant/qdrant_vector_store.py): Kết hợp dense vector (`text-dense`, `COSINE`, `on_disk=True`, `ScalarType.INT8` `always_ram=True`) + sparse vector (`text-sparse` dùng `FastEmbed("Qdrant/bm25")`) + Qdrant Native `FusionQuery(fusion=Fusion.RRF)`. Tạo sẵn payload index cho `user_id`, `category`, `last_accessed`, `model_version` (`KEYWORD`/`INTEGER`), và `document` (`TextIndexParams`).
* [`QdrantHotelStore`](../agent/app/infrastructure/qdrant/qdrant_hotel_store.py): Quản lý `hotels_collection` / `hotels_collection_vllm` với payload index chuyên biệt `city` (`KEYWORD`), `star_rating` (`INTEGER`), `min_price` (`FLOAT`), `location` (`GEO`), `document` (`text`), hỗ trợ pre-filter cứng theo thành phố/sao/giá.
* [`QdrantSemanticCache`](../agent/app/infrastructure/qdrant/qdrant_cache.py): Tra cứu trên `semantic_cache` (hoặc `semantic_cache_vllm` khi provider là `vllm`) với `threshold=0.92`, lọc theo `model_version`, sau đó rerank top-5 bằng `0.8 * cosine + 0.2 * jaccard_lexical`.
* [`QdrantMemoryStore`](../agent/app/infrastructure/qdrant/qdrant_memory_store.py) & [`EmbeddingProvider`](../agent/app/infrastructure/embedding_provider/embedding.py) (đo `EMBEDDING_DURATION_SECONDS`).
* [`HybridRetriever`](../agent/app/retrieval/hybrid_retriever.py), [`BM25Retriever`](../agent/app/retrieval/bm25_search.py), [`RRF`](../agent/app/retrieval/rrf_search.py): Hỗ trợ hybrid retrieval kết hợp dense + BM25 + Reciprocal Rank Fusion ($k=60$).

---

## 14. MCP & Tool Layer (`app/mcp/`)

* [`mcp_client.py`](../agent/app/mcp/mcp_client.py): `DynamicMcpClientManager` đọc [`mcp_servers_config.json`](../agent/app/mcp/mcp_servers_config.json), sinh JWT HS256 (`MCP_CLIENT_TOKEN`, hạn 5 phút) ký bằng `settings.mcp.jwt_secret`, khởi chạy subprocess `python -m app.mcp.server` qua `stdio_client`, và nạp tools sang LangChain via `load_mcp_tools`. Hỗ trợ `reset()` cho LangGraph Studio hot-reload.
* [`server.py`](../agent/app/mcp/server.py): `FastMCP("Unified Domain Action Gateway")` xác thực `MCP_CLIENT_TOKEN` khi khởi động và expose `search_web` + `calculate_execution_time`.
* [`domains/web_tools.py`](../agent/app/mcp/domains/web_tools.py) (`ISS-015 FIXED`): Dùng `AsyncTavilyClient` (fallback `asyncio.to_thread`), `search_depth="basic"`, `max_results=3`, cắt gọn snippet bằng `tiktoken` (tối đa `settings.tavily.max_token_budget = 2000`) — **không còn blocking I/O và không còn 6 LLM calls ngầm**.
* [`local_tools.py`](../agent/app/mcp/local_tools.py) (`ISS-015 FIXED`): Tool `@tool async def search_hotel_database(...)` gọi thẳng `container.embedding_provider.embed()` + `container.hotel_store.hybrid_search_hotels()` (không gọi `transform_user_query`).
* [`tool_registry.py`](../agent/app/mcp/tool_registry.py): `AGENT_TOOL_REGISTRY` cấp phát quyền tool theo domain (`"travel": ["search_web", "search_hotel_database"]`, `"support": ["search_hotel_database"]`, lưu ý `node_support_agent` hiện chạy ở chế độ no-tools).

---

## 15. Security, Logging & Observability (`app/core/`)

* **AI Response Receipt ([`asymmetric_helper.py`](../agent/app/core/helpers/asymmetric_helper.py)):** Ký số **ECDSA SECP256R1 (SHA-256)** lên chuỗi `"{session_id}:{timestamp}:{sha256(full_response)}"` trả kèm cuối mỗi luồng Cache-Miss trên cả HTTP SSE và gRPC (`test_grpc_receipt.py`).
* **Redis Config Encryption ([`crypto_helper.py`](../agent/app/core/helpers/crypto_helper.py)):** Mã hóa **AES-256-GCM** (`nonce 12B + ciphertext + tag 16B`) cho API key người dùng, hỗ trợ key rotation (`redis_encryption_key` + `redis_encryption_old_key`).
* **JWT Helper ([`jwt_helper.py`](../agent/app/core/helpers/jwt_helper.py)):** Sign/verify HS256 dùng cho MCP handshake và gRPC interceptor.
* **Structured & HTML Logging ([`logger.py`](../agent/app/core/logger.py)):** Xuất song song stdout và `logs/agent_platform.html` (`DailyAndSizeRotatingFileHandler`, `5MB` x `5` backups) + `StructuredEventLogger` JSON.
* **Prometheus Metrics ([`metrics.py`](../agent/app/core/metrics.py), [`prometheus.yml`](../agent/prometheus.yml)):** 8 nhóm chỉ số:
  1. Traffic & E2E: `sse_active_streams`, `sse_disconnect_total`, `grpc_active_streams`, `grpc_errors_total`, `agent_requests_total`, `agent_request_duration_seconds` (bucket trần `180s`), `agent_time_to_first_token_seconds` (trần `60s`).
  2. Node & LLM/Tool: `agent_node_duration_seconds` (trần `60s`), `agent_llm_call_duration_seconds`, `agent_llm_call_errors_total`, `agent_tool_call_duration_seconds`.
  3. Safeguards: `langgraph_iteration_count`, `langgraph_forced_termination_total`, `langgraph_duplicate_tool_call_total`.
  4. RAG & Cache: `semantic_cache_requests_total`, `semantic_cache_duration_seconds`, `agent_embedding_duration_seconds`, `agent_rag_retrieval_duration_seconds`, `agent_rag_retrieved_docs_count`.
  5. Cost & Tokens: `agent_token_usage_total`, `agent_estimated_cost_usd`, `agent_cost_per_tier_usd`.
  6. Per-Node Governance: `agent_node_input_tokens` (tới `8192`), `agent_node_output_tokens`, `agent_node_output_truncated_total`.
  7. Complexity Routing: `agent_request_complexity_total`, `agent_iterations_by_complexity`, `agent_tool_calls_by_complexity`, `agent_rework_cycles_by_complexity`, `agent_soft_stop_trigger_total`.
  8. Option C Queue: `llm_queue_depth`, `llm_queue_wait_seconds`, `llm_job_processed_total`.
* **Grafana Dashboards ([`agent/grafana/dashboards/`](../agent/grafana/dashboards/)):** `agent_rag_dashboard.json`, `vllm_dashboard.json`, `k6_load_test_dashboard.json` (scrape mỗi `5s` từ `agent_api:8080`, `agent_grpc:8001`, `vllm-llm`, `vllm-embedding`).

---

## 16. Execution Flows Chi Tiết (Sequence Diagrams)

### 16.1. Flow 1 — Cache-Miss gRPC / SSE Request (Sprint A + ISS-013..017)

```mermaid
sequenceDiagram
    autonumber
    participant Client as Client (SignalR / k6)
    participant Server as gRPC Server / FastAPI
    participant ChatSvc as ChatStreamService
    participant Qdrant as Qdrant (Semantic Cache & Hotels)
    participant Graph as LangGraph Hot-Path
    participant Sem as PrioritySemaphore (SRPT)
    participant vLLM as vLLM (Qwen2.5-7B-AWQ)
    participant MQ as RabbitMQ

    Client->>Server: StreamChat(user_id, session_id, prompt)
    Server->>Server: Auth check + Active Stream inc() + Cancel callback (ISS-014)
    Server->>ChatSvc: stream(user_id, session_id, prompt)
    ChatSvc->>Qdrant: semantic_cache.get(prompt)
    Qdrant-->>ChatSvc: MISS

    ChatSvc->>Graph: astream_events(initial_state)
    Graph->>Sem: acquire(priority=4) [input_guardrail]
    Sem->>vLLM: Tier 1 Structured LLM
    vLLM-->>Graph: intent, complexity, A/B variant

    alt complexity == "medium" or "high"
        Graph->>Sem: acquire(priority=3) [planner]
        Sem->>vLLM: Tier 2 Structured LLM -> tasks[:4]
    else complexity == "low"
        Graph->>Graph: direct_executor_init (0 LLM)
    end

    loop Per Sub-task (Task 1..N)
        Graph->>Sem: acquire(priority=2) [travel_react_agent]
        Sem->>vLLM: Tier 2 ReAct + COMPACT_AGENT_REMINDER
        opt Tool Call Needed (non-duplicate, iter < 8, tools < 10)
            Graph->>Qdrant: search_hotel_database (hybrid RRF)
            Graph->>vLLM: or MCP search_web (AsyncTavilyClient basic)
        end
        Graph->>Sem: acquire(priority=1) [finding_extractor]
        Sem->>vLLM: Tier 1 ExecutorOutput
        Graph--)MQ: 5% random sample -> eval.shadow (fire-and-forget)
        Graph->>Graph: output_guardrail (<5ms regex, max 1 reask)
        Graph->>Graph: task_manager (Context Sandboxing + full state reset)
    end

    Graph->>Sem: acquire(priority=0 - Highest) [final_synthesizer]
    Sem->>vLLM: Tier 2 Streaming (stream_usage=True)
    vLLM-->>ChatSvc: Token Chunks + Disclaimer
    ChatSvc-->>Client: Stream Chunks (on_chat_model_stream)

    ChatSvc->>Qdrant: semantic_cache.set(prompt, full_text)
    opt Non-anonymous user
        ChatSvc--)MQ: fact_extraction_queue
    end
    ChatSvc-->>Client: ECDSA SECP256R1 Receipt
    Note over Server,Client: If client disconnects mid-wait, context done callback cancels asyncio Task immediately (ISS-014)
```

### 16.2. Flow 2 — Semantic Cache Hit Fast-Path

```mermaid
sequenceDiagram
    participant Client
    participant ChatSvc as ChatStreamService
    participant Embed as Qdrant / EmbeddingProvider

    Client->>ChatSvc: Request("Khách sạn 5 sao gần biển Mỹ Khê?")
    ChatSvc->>Embed: embed(prompt) + Qdrant ANN (score >= 0.92, model_version match)
    Embed-->>ChatSvc: Top-5 candidates -> Jaccard Hybrid Rerank HIT
    ChatSvc-->>Client: yield ("chunk", cached_reply)
    Note over Client,ChatSvc: TTFT < 50-500ms. Bỏ qua LangGraph, không gọi LLM, không phát Receipt.
```

---

## 17. Hiệu năng, Bộ Kiểm Thử (`load_tests/`) & Lộ Trình Kiến Trúc Tiếp Theo

### 17.1. Trạng thái Hiệu năng & Các Bản Vá Pha 1 (Đã hoàn thành `cefcf3a`)

* **Vòng 1 (`06/11`–`10/11`):** Khắc phục crash `NameError` ở `worker_main.py` (`ISS-009`), mở context `4096 → 8192` + budget pruning (`0` lỗi HTTP 400 — `ISS-010`), nâng Semaphore `16/12 → 24/24` (`ISS-011`), hard-cap `plan.tasks[:4]` (`ISS-012`).
* **Vòng 2 (`11/11`, 1,000 VUs):** GPU đạt `1,000–1,200 tok/s`, KV Cache `48%`, `0` preemption, nhưng phát hiện **Breadth-First Starvation** (chỉ 16/1,010 luồng cache-miss về đích), **Zombie gRPC Streams** (994 streams kẹt), **MCP Blocking I/O + 6x LLM ngầm** (`tools p95 = 60s`), quên reset `action_history` (`54` lần), và `ShadowEval` 100% tranh chấp GPU (`471` calls).
* **Pha 1 Fixes (`15/11`, `cefcf3a`):** Đã hoàn tất **toàn bộ `ISS-013..017` và `ISS-022`** (SRPT `PrioritySemaphore`, `context.add_done_callback` hủy stream, `AsyncTavilyClient` + bỏ LLM compress/transform thừa, reset `action_history`/`reask_count` + mở rộng `_TRAVEL_KEYWORDS` + reminder từ iter 1, 5% shadow sampling + `stream_usage=True`).

### 17.2. Bộ Kiểm Thử Chuẩn Hóa ([`agent/load_tests/`](../agent/load_tests/))

Bộ test hiệu năng và QA đã được chuẩn hóa theo vai trò QA/Performance Engineer trong [`agent/load_tests/TEST_CASES.md`](../agent/load_tests/TEST_CASES.md):
* **Shared Libraries (`shared/`):** `profiles.js` (11 profiles + aliases + graceful shutdown), `config.js` (env validation + typo guard `CACHED_MODE` + SLA phân tầng theo profile), `questions.js` (`SharedArray`, cache-hit selection, SSE receipt parser, CJK anti-drift), `report.js` (HTML/JSON report với Goodput & Receipt Integrity).
* **Test Runners:** `travel_perf_test.js` (HTTP SSE), `travel_grpc_perf_test.js` (gRPC + SHA-256 receipt verification + reconnect), `functional_e2e_test.js` (20 QA test cases cho Guardrail, Negative 401/403/422/gRPC, Resilience, Multi-Turn).
* **Observability & Validation:** `export_system_metrics.py` (thu thập Prometheus + tự động chấm `GATE-ISS014..017`, `GATE-GPU-KVCACHE`, `GATE-SLA-ERROR`, `GATE-RECEIPT-INTEGRITY`) và `validate_test_assets.py`.

### 17.3. Lộ Trình Tiếp Theo & Production Readiness Gaps

| Hạng mục | Nguồn theo dõi | Nội dung trọng tâm |
|---|---|---|
| **Verify Vòng 3** | `ISSUE_TRACKER.md` | Chạy `functional_e2e_test.js` + `travel_grpc_perf_test.js` (`stepup_heavy`, `mixed`) + `export_system_metrics.py` xác nhận 0 zombie streams, `tools p95 < 3s`, token telemetry live. |
| **Pha 2 Graph & UX** | `ISS-018`, `ISS-019`, `ISS-006` | Fan-out/Fan-in song song 4 sub-tasks bằng LangGraph `Send()` API (giảm độ trễ từ tổng về max), mở rộng `DirectInit`, Progress Streaming từng node (`TTFT < 0.8s`), tách model Tier 1 nhỏ hơn (`1.5B/3B`), thêm `flight_booking` vào `InputGuardrailOutput`. |
| **Sprint B Quality** | `ISS-020`, `ISS-021` | `node_data_grounding` (Shift-Left pre-fetch khách sạn), bộ Ragas CI/CD + Golden Dataset. |
| **Production Infra Gaps** | `production_readiness_evaluation_151126.md` | Triển khai API Gateway/LB (TLS, edge rate limit), JWT validation bắt buộc trên gRPC, Secret Manager thay `.env`, chuyển Docker local lên AKS (CPU + GPU node pools), Alerting rules + Loki log aggregation, đổi credentials mặc định Grafana/RabbitMQ, sửa tham chiếu `settings.claude` còn sót trong `container.py`. |

---

## 18. Cây Thư Mục Chuẩn Hiện Tại

```text
Booking/
├── docs/
│   ├── architecture.md                                  # Tài liệu kiến trúc hiện hành
│   ├── ISSUE_TRACKER.md                                 # Single Source of Truth (25 issues)
│   ├── evaluations/                                     # Đánh giá kiến trúc, guardrails, production readiness
│   ├── guides/                                          # Hướng dẫn concurrency & tuning vLLM
│   ├── plans/                                           # Kế hoạch Sprint A/B, Option C, Phase 1-2, Deployment
│   └── reports/                                         # Báo cáo performance_test & security_test
│
├── website/                                             # ASP.NET Core MVC (.NET 10)
│   ├── Program.cs
│   ├── Controllers/                                     # Account, Booking, Flight, Home, Hotel, Payment, UserProfile
│   ├── Hubs/ChatHub.cs                                  # SignalR <-> gRPC AgentServiceClient
│   ├── Middleware/                                      # CorrelationId, GlobalException, JwtMiddleware
│   ├── Services/                                        # Auth, Booking, Hotel, Amadeus (+ Interfaces)
│   ├── Models/                                          # Domain entities, DTOs, ViewModels
│   ├── Data/                                            # AppDbContext, DbSeeder, hotels_seed.json
│   ├── Migrations/                                      # EF Core SQL Server migrations
│   ├── Protos/chat.proto                                # Proto client cho StreamChat
│   └── Views/ & wwwroot/
│
└── agent/                                               # Cognitive Agent Engine (Python)
    ├── app/
    │   ├── main.py                                      # FastAPI server (:8080) + APScheduler
    │   ├── grpc_server.py                               # gRPC server (:50051, metrics :8001) + ISS-014 cancel
    │   ├── worker_main.py                               # 4 RabbitMQ consumers
    │   ├── api/                                         # auth.py, deps.py, router_registry.py, routes/{chat,config,vision_demo}.py
    │   ├── bootstrap/                                   # container.py, health.py, startup.py
    │   ├── core/                                        # settings.py, concurrency.py (SRPT), metrics.py, cost_model.py, logger.py, helpers/
    │   ├── graph/                                       # workflow.py, state.py, schemas.py, config.py, utils.py
    │   │   └── nodes/                                   # guardrail, planner, executor, extractor, output_guardrail, synthesizer, evaluator (cold-path)
    │   ├── grpc_layer/                                  # auth_interceptor.py, chat_pb2.py, chat_pb2_grpc.py
    │   ├── infrastructure/                              # embedding_provider/, qdrant/{vector,hotel,cache,memory}_store.py
    │   ├── interfaces/                                  # IVector_store, IMemory_store, ISemantic_cache, IEmbedding_provider, IRetriever
    │   ├── mcp/                                         # mcp_client.py, server.py, tool_registry.py, local_tools.py, domains/{core,web}_tools.py
    │   ├── retrieval/                                   # hybrid_retriever.py, bm25_search.py, rrf_search.py
    │   └── services/                                    # job_result_store.py, streaming/, llm/, memory_management/, background_tasks/
    ├── protos/chat.proto                                # Proto nguồn (StreamChat, UpdateProviderConfig, PollJobResult)
    ├── load_tests/                                      # Bộ test k6 + QA chuẩn hóa
    │   ├── shared/                                      # profiles.js, config.js, questions.js, report.js
    │   ├── travel_perf_test.js                          # HTTP SSE load/stress test
    │   ├── travel_grpc_perf_test.js                     # gRPC streaming load/stress test
    │   ├── functional_e2e_test.js                       # QA Functional, Guardrail, Negative & Resilience E2E
    │   ├── http_stream_test.js & grpc_stream_test.js    # Quick sanity scripts
    │   ├── questions_db.json                            # v2.0.0 (60 load + 18 QA + 2 multi-turn)
    │   ├── chat.proto                                   # Đồng bộ với agent/protos/chat.proto
    │   ├── export_system_metrics.py                     # 360° Prometheus + k6 + QA Gates exporter
    │   ├── validate_test_assets.py                      # Offline QA validator
    │   └── TEST_CASES.md                                # Đặc tả 20 test cases chuẩn hóa
    ├── grafana/                                         # Dashboards & provisioning
    ├── serving/vllm/                                    # Config scripts (start_awq_kv_fp8.sh) & benchmarks
    ├── tests/unit/                                      # Pytest unit tests
    ├── docker-compose*.yml                              # Core, 9router, tracing (Langfuse), studio
    ├── prometheus.yml & langgraph.json & workflow.md
    └── requirements.txt
```
