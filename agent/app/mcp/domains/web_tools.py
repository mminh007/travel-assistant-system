# agent/app/mcp/domains/web_tools.py
# ISS-015 FIX: Replaced blocking TavilyClient.search() with AsyncTavilyClient,
# switched to search_depth="basic" and max_results=3, removed all LLM _compress_snippet
# calls (5x LLM calls per search eliminated). Token budget enforced by tiktoken only.
import logging
import asyncio
import tiktoken
from app.core.settings import settings
from app.services.llm.query_transformer import transform_user_query

logger = logging.getLogger("McpRuntimeGateway.WebTools")

# ─── ISS-015: Use AsyncTavilyClient to avoid blocking the event loop ─────────
# The old TavilyClient.search() was synchronous (uses `requests` internally) and
# was called inside an async function, freezing the entire asyncio event loop for
# the duration of the HTTP round-trip (~1-10s). AsyncTavilyClient uses httpx
# internally and is fully awaitable — zero event-loop blockage.
try:
    from tavily import AsyncTavilyClient  # tavily-python >= 0.3.4
    _tavily_key = settings.tavily.api_key.get_secret_value() if settings.tavily.api_key else None
    tavily_async_client = AsyncTavilyClient(api_key=_tavily_key) if _tavily_key else None
except ImportError:
    # Fallback: wrap synchronous client in asyncio.to_thread to prevent blocking
    from tavily import TavilyClient
    _tavily_key = settings.tavily.api_key.get_secret_value() if settings.tavily.api_key else None
    _sync_client = TavilyClient(api_key=_tavily_key) if _tavily_key else None
    tavily_async_client = None
    logger.warning(
        "[WebTools] AsyncTavilyClient not available (upgrade tavily-python >= 0.3.4). "
        "Falling back to asyncio.to_thread wrapper."
    )


async def _do_tavily_search(query: str, search_depth: str, max_results: int) -> dict:
    """
    Thin async wrapper that guarantees non-blocking execution regardless of
    whether AsyncTavilyClient is available.
    """
    if tavily_async_client is not None:
        return await tavily_async_client.search(
            query=query,
            search_depth=search_depth,
            max_results=max_results,
        )
    # Fallback: run sync client in a thread pool to avoid blocking the event loop
    return await asyncio.to_thread(
        _sync_client.search,
        query=query,
        search_depth=search_depth,
        max_results=max_results,
    )


async def search_web_logic(query: str, history_summary: str = "") -> str:
    """
    Executes a real-time web search and compiles context snippets within a
    strict token budget.

    ISS-015 changes vs. previous version:
    - search_depth changed from "advanced" → "basic"  (faster, cheaper)
    - max_results changed from 5 → 3                  (reduces payload size)
    - Removed all _compress_snippet LLM calls          (was 5 LLM calls/search!)
      Snippets are now trimmed deterministically by tiktoken — zero LLM cost,
      ~30-50ms vs ~1-2s per snippet previously.
    - Switched to AsyncTavilyClient / asyncio.to_thread — event loop never blocks.
    - Removed transform_user_query from search path    (agent already refines query)
    """
    if tavily_async_client is None and (_sync_client is None if 'AsyncTavilyClient' not in dir() else True):
        logger.error("❌ [TAVILY CONFIGURATION ERROR] Missing TAVILY_API_KEY inside environment scopes.")
        return "Search Component Error: Tavily API Key is not configured."

    # Quick guard: check if any client is available
    _has_client = (tavily_async_client is not None) or (
        # _sync_client may be defined in fallback branch
        '_sync_client' in globals() and globals().get('_sync_client') is not None
    )
    if not _has_client:
        logger.error("❌ [TAVILY CONFIGURATION ERROR] Missing TAVILY_API_KEY inside environment scopes.")
        return "Search Component Error: Tavily API Key is not configured."

    try:
        logger.info(f"==> [Tavily Search] Query: '{query}' (depth=basic, max_results=3)")

        # ISS-015: transform_user_query removed from hot-path — the ReAct agent
        # already refines queries before calling tools. Keeping it here doubled
        # LLM calls and caused name-translation errors on Vietnamese proper nouns.
        response = await _do_tavily_search(
            query=query,
            search_depth="basic",   # ISS-015: was "advanced"
            max_results=3,          # ISS-015: was 5
        )

        results = response.get("results", [])
        if not results:
            logger.warning(f"==> [Tavily Search] Query returned empty results for: '{query}'")
            return f"No verified web context found for query: '{query}'."

        # ─── TOKEN BUDGET ENFORCEMENT (tiktoken only — no LLM) ───────────────
        MAX_TOOL_TOKEN_BUDGET = settings.tavily.max_token_budget

        try:
            encoding = tiktoken.encoding_for_model(settings.nine_router.tier1_fast_model)
        except KeyError:
            encoding = tiktoken.get_encoding("cl100k_base")

        compiled_context_chunks: list[str] = []
        current_token_count = 0

        for idx, result in enumerate(results):
            title   = result.get("title", "No Title")
            link    = result.get("url", "No Source URL")
            # ISS-015: use raw content directly — tiktoken trims to budget instead of LLM
            snippet = result.get("content", "")

            formatted_chunk = (
                f"[{idx+1}] Source: {title}\n"
                f"   Link: {link}\n"
                f"   Fact: {snippet}\n\n"
            )
            chunk_tokens = len(encoding.encode(formatted_chunk))

            if current_token_count + chunk_tokens > MAX_TOOL_TOKEN_BUDGET:
                remaining_budget = MAX_TOOL_TOKEN_BUDGET - current_token_count
                if remaining_budget > 20:
                    truncated_text = encoding.decode(
                        encoding.encode(formatted_chunk)[:remaining_budget]
                    )
                    compiled_context_chunks.append(f"{truncated_text}... [BUDGET LIMIT]")
                break

            compiled_context_chunks.append(formatted_chunk)
            current_token_count += chunk_tokens

        logger.info(
            f"==> [Tavily Search] Compiled {len(compiled_context_chunks)} result(s), "
            f"{current_token_count}/{MAX_TOOL_TOKEN_BUDGET} tokens."
        )
        return "".join(compiled_context_chunks)

    except Exception as search_err:
        logger.error(f"❌ [TOOL COMPONENT FAILURE] Tavily search failed -> {search_err}")
        return f"External Intelligence System Error: Unable to complete search task due to: {search_err}"