# ✈️ Travel Assistant System

> A full-stack, AI-powered travel booking platform pairing a production-grade **ASP.NET Core MVC (.NET 10)** web portal with an asynchronous **LangGraph multi-agent AI engine** — engineered around a fast & safe hot-path (`output_guardrail` inline + async RabbitMQ shadow evaluation), SRPT concurrency control, interchangeable **vLLM** / **9Router** inference backends, Qdrant Hybrid RAG & semantic caching, and ES256 cryptographic AI receipts.

---

## 📑 Table of Contents

- [🚀 Overview](#-overview)
- [🛠️ System Architecture](#️-system-architecture)
- [✨ Key Features](#-key-features)
- [📚 Core Documentation Index](#-core-documentation-index)
- [🗝️ Tech Stack](#️-tech-stack)
- [🔗 Project Structure](#-project-structure)
- [🤖 LLM Provider System](#-llm-provider-system)
- [⚡ Prerequisites](#-prerequisites)
- [🚀 Getting Started](#-getting-started)
- [🔧 Infrastructure & Ports Directory](#-infrastructure--ports-directory)
- [📊 Observability, Metrics & Tracing](#-observability-metrics--tracing)
- [🚀 Performance & Load Testing](#-performance--load-testing)
- [🧪 Running Automated Tests](#-running-automated-tests)
- [🔒 Security & Verifiable AI Receipts](#-security--verifiable-ai-receipts)
- [🤝 Contributing](#-contributing)

---

## 🚀 Overview

The **Travel Assistant System** unifies hotel/flight search, booking, Stripe checkout, and a real-time conversational AI travel advisor into two decoupled layers:

1. **User Portal (`website/`):** An **ASP.NET Core MVC (.NET 10)** application backed by **SQL Server (EF Core 10)** with JWT HTTP-only cookie authentication + refresh token rotation, hotel catalog search (seeded with 100 Vietnamese hotels), Amadeus flight search (with automatic mock fallback), Stripe embedded/hosted checkout & webhook reconciliation, and real-time AI streaming through a **SignalR `ChatHub`** (`/chatHub`) connected to the agent over HTTP/2 gRPC.
2. **Cognitive Agent Engine (`agent/`):** A **Python 3.11+ / LangGraph** multi-agent system serving unified streaming over **FastAPI SSE** (`POST /api/chat/stream`, port `8080`) and **Async gRPC** (`AgentService.StreamChat` & `PollJobResult`, port `50051`). It combines **Qdrant Hybrid RAG (INT8 Dense + BM25 + RRF)**, `model_version`-anchored semantic caching, **Redis `AsyncRedisSaver`** multi-turn checkpointing, **FastMCP** tools, and **4 RabbitMQ background workers** (memory mining, hotel sync, async shadow evaluation, and optional priority LLM queueing).

---

## 🛠️ System Architecture

```mermaid
flowchart TD
    CLIENT["Web Browser / External Client"] -->|HTTP / SignalR WebSockets| WEB
    CLIENT -->|Direct HTTP SSE :8080| API

    subgraph WEBSITE["Layer 1: Website Portal (ASP.NET Core MVC · .NET 10)"]
        WEB["MVC Controllers & Razor Views\nAccount · Hotel · Flight · Booking · Payment · UserProfile"]
        MW["Middleware Pipeline\nCorrelationId · GlobalException · JwtMiddleware"]
        SVC["Domain Services\nAuthService · HotelService · BookingService · AmadeusService · Stripe"]
        HUB["SignalR ChatHub (/chatHub)\nGrpc.Net.Client + Correlation/Auth Metadata"]
        SQL[("SQL Server (BookingDb)\nEF Core 10 · 6 Entities")]
        WEB --> MW --> SVC --> SQL
        WEB --> HUB
    end

    HUB -->|HTTP/2 gRPC :50051| GRPC

    subgraph AGENT["Layer 2: Cognitive Agent Engine (Python 3.11+ · Docker Compose)"]
        API["FastAPI Server (:8080)\n/api/chat/stream · /api/config/provider · /metrics\n+ 24h APScheduler Pruning"]
        GRPC["Async gRPC Server (:50051, metrics :8002→8001)\nUserOwnershipInterceptor · Client Cancel Guard"]
        STREAM["ChatStreamService\nSemantic Cache → Hot-Path Graph (or Option C Queue) → ES256 Receipt"]
        API --> STREAM
        GRPC --> STREAM

        GRAPH["LangGraph Hot-Path (13 Nodes)\ninput_guardrail → planner / direct_executor_init\n→ travel_react_agent ↔ tools (MCP + Local)\n→ finding_extractor → output_guardrail (cap 1 re-ask)\n→ task_manager (Context Sandbox) → final_synthesizer"]

        STREAM -->|Cache Miss| GRAPH
        STREAM -.->|Cache Hit TTFT < 50ms| SCACHE[("Qdrant Semantic Cache\nsemantic_cache[_vllm]")]
        GRAPH -->|SRPT PrioritySemaphore| LLM["LLM Provider Layer\nvLLM (Qwen2.5-7B-AWQ :18000 + Qwen3-Embed :8081)\nor 9Router Cloud Proxy (:20128)"]
        GRAPH -->|Local Tool| QHOTEL[("Qdrant Hotel Store\nhotels_collection[_vllm]")]
        GRAPH -->|Stdio MCP + HS256 JWT| MCP["FastMCP Subprocess\nAsyncTavilyClient (search_web)"]
        GRAPH -->|Checkpointer & Slots| REDIS[("Redis Stack (:6379)\nAsyncRedisSaver · Configs · Jobs")]

        subgraph WORKERS["Background Worker Container (app/worker_main.py)"]
            W1["MemoryWorker\nfact_extraction_queue"]
            W2["HotelSyncHandler\nhotel_sync_queue"]
            W3["ShadowEvalWorker\neval.shadow (FactChecker + Evaluator)"]
            W4["LLMWorker (Option C)\nllm.requests (x-max-priority=3)"]
        end

        MQ["RabbitMQ Broker (:5672 / UI :15672)\nDLX + DLQ per Queue"]
        STREAM -->|Auth Memory & Option C| MQ
        GRAPH -.->|5% Sampled Eval| MQ
        MQ --> W1 & W2 & W3 & W4
        W1 --> QMEM[("Qdrant Memory\nlong_term_memory[_vllm]")]
        W2 --> QHOTEL
        W3 --> LLM
        W3 --> LF["Langfuse (:3000)\nTraces & Quality Scores"]
    end

    API & GRPC & LLM -.->|/metrics scrape 5s| PROM["Prometheus (:9090)"]
    PROM --> GRAF["Grafana (:3001)\n3 Provisioned Dashboards"]
```

---

## ✨ Key Features

* **Fast & Safe Multi-Agent Hot-Path:** 13-node LangGraph workflow with Tier-1 `input_guardrail`, complexity-based routing (`low` fast-path vs. `medium`/`high` planner), ReAct tool execution, two-phase `finding_extractor`, and ultra-fast inline `output_guardrail` (`<5ms` regex or optional Guardrails AI Hub classifier, max `1` re-ask).
* **Asynchronous Shadow Evaluation & Langfuse Scoring:** Heavy LLM fact-checking (`node_fact_checker`) and multi-axis rubric evaluation (`node_evaluator_agent`) run off the hot path via RabbitMQ (`eval.shadow`, 5% sampled on non-low queries) and publish quality scores directly to Langfuse.
* **O(1) Multi-Turn Working Memory:** Persists structured `TravelSlots` (destination, dates, budget, travelers, preferences) and deduplicated `user_constraints` across turns in Redis (`AsyncRedisSaver`) alongside bounded compact conversation history.
* **SRPT Concurrency Control & Optional Priority Queue:** Custom min-heap `PrioritySemaphore` prevents breadth-first starvation under load by prioritizing near-completion stages (`final_synthesizer` > `finding_extractor` > `travel_react_agent` > `input_guardrail`). Supports optional **Option C** RabbitMQ priority queueing (`USE_LLM_QUEUE=True`, `x-max-priority=3`) with `PollJobResult`.
* **Interchangeable LLM Backends:** Switch between self-hosted **vLLM** (`Qwen/Qwen2.5-7B-Instruct-AWQ` + `Qwen/Qwen3-Embedding-4B`, `8192` context, prefix caching & chunked prefill) and **9Router** (OpenAI, Claude, Gemini, DeepSeek) via `LLM_PROVIDER`, with automatic Qdrant collection dimension isolation.
* **Hybrid RAG & Versioned Semantic Caching:** Qdrant native hybrid search combining INT8-quantized dense vectors, `fastembed` `Qdrant/bm25` sparse vectors, and Reciprocal Rank Fusion (`Fusion.RRF`), paired with `model_version`-anchored semantic caching (`cosine >= 0.92` + Jaccard rerank).
* **Dual-Transport Streaming & Verifiable AI Receipts:** Shared `ChatStreamService` powers both FastAPI SSE (`/api/chat/stream`) and Async gRPC (`AgentService.StreamChat`), signing every cache-miss completion with an **ECDSA SECP256R1 (ES256)** digital receipt.
* **Full Travel Booking Web Portal:** ASP.NET Core MVC (.NET 10) portal with hotel search & room availability, Amadeus flight search, Stripe Checkout (embedded & hosted) + webhook handling, booking history with 24-hour cancellation enforcement, and SignalR live chat.
* **Enterprise Observability & k6 QA Suite:** 28 Prometheus metrics across 8 groups, 3 auto-provisioned Grafana dashboards, Langfuse tracing, and a v2.0.0 k6 suite (20 standardized test cases across 11 load profiles up to 1000 VUs).

---

## 📚 Core Documentation Index

| Documentation | File Path | Focus Area |
|---|---|---|
| **Full-Stack Architecture Spec** | [`docs/architecture.md`](docs/architecture.md) | Complete end-to-end architecture across Website (.NET 10), Agent hot-path, workers, and sequence diagrams. |
| **Cognitive Agent Specification** | [`agent/README.md`](agent/README.md) | Deep dive into all 13 LangGraph nodes, `AgentState`, `output_guardrail`, `PrioritySemaphore`, workers, and MCP tools. |
| **Service Ports & API Directory** | [`agent/docs/guides/api_document.md`](agent/docs/guides/api_document.md) | Complete reference of Docker host ports, URLs, API endpoints, and default service credentials. |
| **Metrics Tracking Reference** | [`agent/docs/guides/metrics_tracking.md`](agent/docs/guides/metrics_tracking.md) | Full catalog of Prometheus metrics (Traffic, TTFT, Nodes, Safeguards, RAG/Cache, Tokens/Cost, vLLM, k6). |
| **Structured Output Design Guide** | [`agent/docs/guides/structured_output_design_guide.md`](agent/docs/guides/structured_output_design_guide.md) | Rationale for two-phase generation/extraction separation and cross-provider structured output handling. |
| **LLM Confusion Matrix Guide** | [`agent/docs/guides/confusion_matrix_for_llm_systems.md`](agent/docs/guides/confusion_matrix_for_llm_systems.md) | Evaluation methodology for guardrail precision/recall and hallucination quality gates. |
| **vLLM Deployment on vast.ai** | [`agent/docs/vast_setup_vllm.md`](agent/docs/vast_setup_vllm.md) | Step-by-step setup for co-located LLM + Embedding servers on a single RTX 3090 (24GB VRAM). |
| **QA & k6 Test Specification** | [`agent/load_tests/TEST_CASES.md`](agent/load_tests/TEST_CASES.md) | 20 standardized functional, resilience, performance, and negative test cases with Go/No-Go SLAs. |
| **Master Agent Manifest** | [`agent/workflow.md`](agent/workflow.md) | Operational principles, tool directives, and anti-drift language matching rules loaded by agent prompts. |

---

## 🗝️ Tech Stack

### Website (Frontend & Web Layer)
* **Framework:** ASP.NET Core MVC (`net10.0`)
* **Database & ORM:** SQL Server + Entity Framework Core `10.0.9` (6 domain entities, 3 migrations, 100 seeded hotels)
* **Real-Time Chat Bridge:** SignalR (`/chatHub`) + `Grpc.Net.Client` `2.80.0` (`Protos/chat.proto`)
* **Payments:** `Stripe.net` `52.1.0` (Embedded & Hosted Checkout + Webhook verification)
* **Flight Search:** Amadeus Travel API (`/v2/shopping/flight-offers`, OAuth2 token caching + mock fallback)
* **Authentication & Security:** JWT Bearer (`15m` access + `7d` refresh token rotation in `HttpOnly` `Secure` `SameSite=Lax` cookies), `CorrelationIdMiddleware`, `GlobalExceptionMiddleware`

### Agent Engine (AI & Cognitive Layer)
* **Runtime & Orchestration:** Python 3.11+, LangGraph (`StateGraph`), LangChain (`langchain-openai`, `langchain-mcp-adapters`)
* **APIs & Streaming:** FastAPI + Uvicorn (`:8080`), Async `grpcio` (`:50051` + Prometheus `:8001`→host `:8002`), `APScheduler`
* **Inference Backends:** **vLLM** (`Qwen/Qwen2.5-7B-Instruct-AWQ` + `Qwen/Qwen3-Embedding-4B`) or **9Router** (`:20128`)
* **Tool Protocol & Search:** Model Context Protocol (`FastMCP` over stdio with HS256 JWT handshake), `AsyncTavilyClient` (`tiktoken` 2000-token cap), Local Qdrant Hotel Search
* **Vector DB & Hybrid RAG:** Qdrant (`INT8` Scalar Quantization + `fastembed` `Qdrant/bm25` + native `Fusion.RRF`)
* **Session & Job Store:** Redis Stack (`AsyncRedisSaver`, encrypted `user_config:*`, Option C `llm_result:*`)
* **Async Workers:** RabbitMQ 3 Management (`aio-pika`, 4 durable queues with DLX/DLQ)
* **Observability & Testing:** Prometheus `v2.51.0` (native histograms), Grafana `10.4.1`, Langfuse v2, k6, Pytest

---

## 🔗 Project Structure

```
travel-assistant-system/
├── docs/
│   └── architecture.md                        # End-to-end full-stack architecture specification
│
├── website/                                   # ASP.NET Core MVC Portal (.NET 10)
│   ├── Controllers/                           # Home, Account, Hotel, Flight, Booking, Payment, UserProfile
│   ├── Data/                                  # AppDbContext, DbSeeder, hotels_seed.json (100 hotels)
│   ├── Hubs/
│   │   └── ChatHub.cs                         # [Authorize] SignalR Hub streaming from gRPC agent
│   ├── Middleware/                            # CorrelationId, GlobalException, JwtMiddleware
│   ├── Migrations/                            # EF Core SQL Server migrations
│   ├── Models/                                # Domain (User, RefreshToken, Hotel, RoomType, BookingRecord, Payment), DTOs, ViewModels
│   ├── Protos/chat.proto                      # Client gRPC contract (StreamChat)
│   ├── Services/                              # AuthService, HotelService, BookingService, AmadeusService + Interfaces
│   ├── Views/ & wwwroot/                      # Razor Views, modular JS, SignalR client
│   ├── Program.cs                             # DI, JWT/Cookie auth, SignalR, gRPC client, startup seeding
│   └── Booking.Web.csproj
│
├── agent/                                     # Python Cognitive Agent Engine
│   ├── app/
│   │   ├── graph/
│   │   │   ├── nodes/                         # guardrail, planner, executor, extractor, output_guardrail, synthesizer, evaluator (async)
│   │   │   ├── workflow.py                    # 13-node StateGraph compiler, routers & LangGraph Studio factory
│   │   │   ├── state.py                       # AgentState TypedDict (slots, safeguards, extraction, eval scores)
│   │   │   ├── schemas.py                     # Pydantic schemas (TravelSlots, InputGuardrailOutput, ExecutorOutput, etc.)
│   │   │   ├── config.py                      # Tiered LLM factory, 3-level caching & invoke_llm_with_limit()
│   │   │   └── utils.py                       # Token audit, message pruning, compact history & manifest loader
│   │   ├── api/                               # FastAPI router_registry, auth (X-User-Id), deps, routes (chat, config, vision_demo)
│   │   ├── grpc_layer/                        # Generated protobuf stubs & UserOwnershipInterceptor
│   │   ├── bootstrap/                         # Singleton Container, startup lifecycle & Redis/LLM health pings
│   │   ├── core/                              # Settings, PrioritySemaphore (SRPT), cost_model, metrics, langfuse_scores, helpers (ES256, AES-256-GCM, HS256)
│   │   ├── infrastructure/                    # EmbeddingProvider & Qdrant stores (vector, memory, hotel, semantic_cache)
│   │   ├── retrieval/                         # HybridRetriever, BM25Retriever, RRF fusion
│   │   ├── mcp/                               # FastMCP stdio server (search_web, core_tools), local_tools (search_hotel_database), tool_registry
│   │   ├── services/
│   │   │   ├── streaming/chat_stream_service.py # Unified SSE & gRPC streaming engine + Option C queue dispatch
│   │   │   ├── background_tasks/              # rabbitmq_publisher, hotel_sync_handler, shadow_eval_worker, llm_queue_publisher, llm_worker, pruning_policy
│   │   │   ├── memory_management/             # MemoryService & MemoryWorker
│   │   │   ├── llm/                           # FactExtractor & QueryTransformer
│   │   │   └── job_result_store.py            # Redis job status & result polling store
│   │   ├── main.py                            # FastAPI server entrypoint (:8080)
│   │   ├── grpc_server.py                     # Async gRPC server entrypoint (:50051, metrics :8001)
│   │   └── worker_main.py                     # 4-consumer RabbitMQ background worker entrypoint
│   ├── protos/chat.proto                      # Full gRPC proto (StreamChat, PollJobResult, UpdateProviderConfig)
│   ├── scripts/seed_hotels.py                 # Syncs SQL Server BookingDb hotels into Qdrant hotels_collection
│   ├── serving/vllm/                          # Launch configs (baseline→awq_kv_fp8, embedding) & 6 benchmark suites
│   ├── load_tests/                            # k6 v2.0.0 suite (SSE, gRPC, E2E functional, 11 profiles, metrics exporter, asset validator)
│   ├── grafana/                               # Auto-provisioned Prometheus datasource & 3 JSON dashboards
│   ├── docs/                                  # Guides (API, metrics, structured output, confusion matrix) & vast.ai vLLM setup
│   ├── tests/unit/                            # 8 Pytest unit test suites (31 tests)
│   ├── docker-compose.yml                     # Core stack + k6 perftest/loadtest profiles
│   ├── docker-compose.9router.yml             # Optional 9Router multi-cloud gateway
│   ├── docker-compose.tracing.yml             # Optional Langfuse v2 + PostgreSQL tracing stack
│   ├── docker-compose.studio.yml              # Optional LangGraph Studio dev server
│   ├── prometheus.yml                         # Prometheus scrape configuration
│   ├── workflow.md                            # Master agent prompt manifest
│   └── README.md                              # Detailed Agent Engine architecture specification
│
└── README.md                                  # Project root documentation
```

---

## 🤖 LLM Provider System

Controlled by `LLM_PROVIDER` in `agent/.env` (note: `agent/docker-compose.yml` defaults to `vllm`, while `Settings` defaults to `nine_router` when running outside Compose):

### vLLM (Self-Hosted GPU Serving — Docker Compose Default)

| Server | Default Model | Port (Host / Compose) | Context | Role |
|---|---|---|---|---|
| **LLM Server** | `Qwen/Qwen2.5-7B-Instruct-AWQ` *(fallback in `.env.example`: `3B-AWQ`)* | `18000` (`host.docker.internal:18000/v1`) | `8192` | Classification, planning, ReAct tool calling (`hermes` parser), extraction & synthesis |
| **Embedding Server** | `Qwen/Qwen3-Embedding-4B` | `10100` (forwarded to host `8081`) | `4096` | Dense `2560`-dim vectors for Qdrant Hybrid RAG & semantic cache |

> Qdrant automatically isolates collections (`long_term_memory_vllm`, `hotels_collection_vllm`, `semantic_cache_vllm`) in `vllm` mode so `2560`-dim and `1536`-dim embeddings never collide. See [`agent/docs/vast_setup_vllm.md`](agent/docs/vast_setup_vllm.md) for co-located RTX 3090 deployment.

### 9Router (Managed Multi-Cloud Proxy)

| Model Tier | Default Model | Workloads |
|---|---|---|
| **Tier 1 (Fast & Low-Cost)** | `gpt-4o-mini` | `input_guardrail`, `support_agent`, `clarification_agent`, `finding_extractor`, `fact_checker`, `FactExtractor` |
| **Tier 2 (Balanced Reasoning)** | `gpt-4o` | `planner`, `travel_react_agent`, `final_synthesizer`, `evaluator_agent` |
| **Tier 3 (Deep Reasoning)** | `o1-mini` | Complex algorithmic optimization |

### Switching Providers

Edit `agent/.env`:
```env
# Option A: vLLM Self-Hosted (Default in docker-compose.yml)
LLM_PROVIDER=vllm
VLLM_BASE_URL=http://host.docker.internal:18000/v1
VLLM_EMBEDDING_BASE_URL=http://host.docker.internal:8081/v1
VLLM_MODEL=Qwen/Qwen2.5-7B-Instruct-AWQ
VLLM_EMBEDDING_MODEL=Qwen/Qwen3-Embedding-4B
VLLM_MAX_CONTEXT_TOKENS=8192
VLLM_API_KEY=EMPTY

# Option B: 9Router Multi-Cloud Proxy
LLM_PROVIDER=nine_router
NINE_ROUTER_BASE_URL=http://ninerouter:20128/v1
NINE_ROUTER_API_KEY=nine-router-key
```

---

## ⚡ Prerequisites

* **Container Runtime:** [Docker Desktop](https://www.docker.com/products/docker-desktop/) with Docker Compose v2+
* **Web Portal:** [.NET 10 SDK](https://dotnet.microsoft.com/download/dotnet/10.0) + SQL Server
* **Local Python Dev/Tests:** Python 3.11+
* **Credentials & Keys:**
  * vLLM endpoint (local GPU or vast.ai) **or** commercial LLM API key(s) configured in 9Router
  * [Tavily API Key](https://tavily.com/) (for `search_web` MCP tool)
  * [Stripe](https://stripe.com/) test keys (for checkout & webhooks)
  * [Amadeus](https://developers.amadeus.com/) credentials *(optional — falls back to mock flights automatically if omitted)*

---

## 🚀 Getting Started

### 1. Clone Repository
```bash
git clone https://github.com/mminh007/travel-assistant-system.git
cd travel-assistant-system
```

### 2. Configure Environment Variables

**Agent (`agent/.env`):**
```bash
cd agent
cp .env.example .env
```
Populate `TAVILY_API_KEY`, `MCP_JWT_SECRET`, `SECURITY_AI_RECEIPT_PRIVATE_KEY` / `PUBLIC_KEY`, `SECURITY_REDIS_ENCRYPTION_KEY`, and your LLM provider URLs/keys.

**Website (`website/.env`):**
Create `website/.env` with your SQL Server, JWT, Stripe, and optional Amadeus keys:
```env
ConnectionStrings__DefaultConnection=Server=localhost;Database=BookingDb;Trusted_Connection=True;TrustServerCertificate=True;
JwtSettings__SecretKey=YourSuperSecretKeyWithAtLeast32CharactersLong!
JwtSettings__Issuer=BookingApp
JwtSettings__Audience=BookingAppUsers
StripeSettings__SecretKey=sk_test_...
StripeSettings__PublishableKey=pk_test_...
StripeSettings__WebhookSecret=whsec_...
```

### 3. Initialize Docker Network & Optional Stacks
```bash
cd agent

# Create shared external Docker network (required once)
docker network create agent_network

# Optional: Start 9Router Cloud Proxy (if using LLM_PROVIDER=nine_router)
docker compose -f docker-compose.9router.yml up -d

# Optional: Start Langfuse v2 Tracing & Quality Evaluation Dashboard (:3000)
docker compose -f docker-compose.tracing.yml up -d
```

### 4. Start Core Agent Engine Stack
```bash
cd agent
docker compose up -d --build
docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"
```

### 5. Run ASP.NET Core Website & Seed Qdrant Hotels
In a new terminal:
```bash
cd website
dotnet restore
dotnet ef database update
dotnet run
```
The web portal launches at `https://localhost:7129` (and `http://localhost:5177`) and automatically seeds 100 Vietnamese hotels into SQL Server (`BookingDb`).

To populate Qdrant (`hotels_collection[_vllm]`) from SQL Server so the AI agent's `search_hotel_database` tool can query them:
```bash
cd agent
python scripts/seed_hotels.py
```

---

## 🔧 Infrastructure & Ports Directory

| Service | Container Name | Host Port / URL | Credentials | Description |
|---|---|---|---|---|
| **Website Portal** | *(local `dotnet run`)* | `https://localhost:7129`<br>`http://localhost:5177` | Registered User | ASP.NET Core MVC booking portal + SignalR `/chatHub` |
| **FastAPI REST & SSE** | `booking_api_server` | [http://localhost:8080](http://localhost:8080) (`/docs`, `/metrics`) | `X-User-Id` | HTTP SSE (`/api/chat/stream`), provider config, 24h Qdrant pruning |
| **Agent gRPC Engine** | `booking_grpc_server` | `localhost:50051`<br>Metrics: [http://localhost:8002/metrics](http://localhost:8002/metrics) | `x-user-id` / JWT | Binary streaming (`StreamChat`, `PollJobResult`) consumed by SignalR |
| **Background Workers** | `booking_memory_worker` | *(internal)* | — | 4 RabbitMQ consumers (`fact_extraction`, `hotel_sync`, `eval.shadow`, `llm.requests`) |
| **Qdrant Vector DB** | `booking_qdrant_server` | [http://localhost:6333/dashboard](http://localhost:6333/dashboard)<br>gRPC: `6334` | — | Hybrid RAG (INT8 + BM25 + RRF), memory store & semantic cache |
| **Redis Stack** | `booking_redis` | `localhost:6379` | — | `AsyncRedisSaver` checkpointer, encrypted configs, Option C job store |
| **RabbitMQ Broker** | `booking_rabbitmq` | [http://localhost:15672](http://localhost:15672)<br>AMQP: `5672` | `guest` / `guest` | Durable queues with DLX/DLQ for all async workers |
| **Prometheus** | `booking_prometheus` | [http://localhost:9090](http://localhost:9090) | — | Scrapes HTTP, gRPC & vLLM metrics (`5s`) + k6 remote-write |
| **Grafana** | `booking_grafana` | [http://localhost:3001](http://localhost:3001) | `admin` / `admin` | 3 auto-provisioned dashboards (Agent/RAG, k6 Load, vLLM) |
| **Langfuse** *(optional)* | `langfuse_server` | [http://localhost:3000](http://localhost:3000) (PG: `5432`) | Setup on 1st boot | Trace inspection & async shadow evaluation scoreboards |
| **9Router** *(optional)* | `booking_9router` | [http://localhost:20128](http://localhost:20128) | Dashboard config | Multi-cloud OpenAI-compatible routing proxy |
| **LangGraph Studio** *(optional)* | `booking_langgraph_studio` | [http://localhost:8123](http://localhost:8123) | — | Interactive visual graph debugger (`docker-compose.studio.yml`) |

See [`agent/docs/guides/api_document.md`](agent/docs/guides/api_document.md) for complete endpoint details.

---

## 📊 Observability, Metrics & Tracing

The platform instruments **28 Prometheus metrics** across 8 groups (scraped every 5s with native histograms):
1. **Streaming Traffic & Latency:** Active SSE/gRPC streams, client disconnects, TTFT, E2E durations.
2. **Graph & LLM Execution:** Per-node durations, LLM call latencies, error counters, tool latencies.
3. **Programmatic Safeguards:** ReAct iteration histograms, forced terminations (`max_iterations`, `budget_depleted`, `duplicate_action`), duplicate tool call catches.
4. **Hybrid RAG & Semantic Caching:** Cache hit/miss ratios, embedding latency, Qdrant retrieval latency & volume.
5. **Token Governance & Cost Attribution:** Tier-1/Tier-2 input & output token counters, USD cost estimates, per-node truncation counters.
6. **Complexity Distribution:** Query counts across `low`, `medium`, and `high` complexity tiers.
7. **Option C Priority Queue:** Queue depth, wait time, and processed job statuses.
8. **vLLM Engine Health:** KV cache %, prefix cache hit rate, waiting queues, preemptions, generation tok/s, and embedding throughput.

Three dashboards are pre-provisioned in Grafana (`agent/grafana/dashboards/`): `agent_rag_dashboard.json`, `k6_load_test_dashboard.json`, and `vllm_dashboard.json`. See [`agent/docs/guides/metrics_tracking.md`](agent/docs/guides/metrics_tracking.md).

---

## 🚀 Performance & Load Testing

The standardized **k6 v2.0.0 QA & Performance Suite** (`agent/load_tests/`) ships with 60 load prompts (`low`/`medium`/`high`), 18 QA prompts (out-of-domain, ambiguous, support/security, adversarial), 2 multi-turn flows, and **11 load profiles** (`smoke`, `baseline`, `cache_warm`, `stepup` 10→200 VUs, `stepup_heavy` 300→1000 VUs, `stress_300/500/700/1000`, `soak`, `spike`).

```powershell
cd agent

# Functional E2E QA suite (guardrails, negative checks, resilience, multi-turn)
docker compose --profile loadtest run --rm -e K6_SCRIPT=functional_e2e_test.js k6_load_test

# HTTP SSE staircase step-up load test (10 → 50 → 100 → 200 VUs)
docker compose --profile perftest run --rm -e STAGE_PROFILE=stepup -e CACHE_MODE=unique k6_perf_test

# gRPC Streaming staircase step-up load test
docker compose --profile perftest run --rm -e STAGE_PROFILE=stepup -e CACHE_MODE=unique k6_grpc_perf_test

# Export unified Prometheus + k6 release gate report
python load_tests/export_system_metrics.py
```

Full test case definitions and Go/No-Go SLAs are documented in [`agent/load_tests/TEST_CASES.md`](agent/load_tests/TEST_CASES.md).

---

## 🧪 Running Automated Tests

```bash
# Agent Unit Tests (8 files, 31 tests: JWT auth, AES-GCM crypto, routing, worker, ISS-023/024/025)
cd agent
pip install -r requirements.txt
pytest tests/unit/ -v

# Static Validation of k6 QA Assets & Proto Sync
python load_tests/validate_test_assets.py

# ES256 gRPC Receipt Verification Test
python test_grpc_receipt.py

# vLLM Serving Connectivity Check
python serving/vllm/test_connection.py

# Website Build Verification (.NET 10)
cd ../website
dotnet build
```

---

## 🔒 Security & Verifiable AI Receipts

* **Cryptographic AI Receipts (ES256):** Every cache-miss completion signs `session_id:timestamp:SHA256(response_text)` using **ECDSA SECP256R1 + SHA-256** (`key_id: secp256r1-default-key`), delivered in both SSE and gRPC responses for verifiable provenance.
* **Defense-in-Depth Auth & BOLA Protection:** Website issues `HttpOnly`/`Secure` JWT cookies (`15m`) + rotating refresh tokens (`7d`); FastAPI enforces `X-User-Id` ownership checks (`403` on mismatch); gRPC `UserOwnershipInterceptor` validates `x-user-id` or HS256 JWT (with optional TLS/mTLS).
* **Encrypted Secrets at Rest:** User-supplied provider keys stored in Redis are encrypted with **AES-256-GCM** supporting zero-downtime key rotation.
* **Authenticated MCP Subprocesses:** `DynamicMcpClientManager` signs a short-lived (5-minute) HS256 JWT (`MCP_CLIENT_TOKEN`) verified by `FastMCP` on startup.
* **Input & Output Safeguards:** Hard `8000`-character prompt limits on HTTP and gRPC, inline `output_guardrail` blocking injection/XSS/off-topic outputs, and immediate gRPC disconnect cancellation preventing zombie stream resource exhaustion.

---

## 🤝 Contributing

1. Fork the repository
2. Create a topic branch: `git checkout -b feature/your-feature-name`
3. Commit your changes following [Conventional Commits](https://www.conventionalcommits.org/): `git commit -m "feat: description"`
4. Push to branch: `git push origin feature/your-feature-name`
5. Open a Pull Request with verification test logs.

---

<p align="center">
Built with LangGraph · ASP.NET Core (.NET 10) · vLLM · 9Router · Qdrant · Redis · RabbitMQ · Prometheus · Grafana · Langfuse
</p>
