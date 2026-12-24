# app/graph/config.py
import hashlib
import dataclasses
from functools import lru_cache
from typing import Dict, Any, Optional
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.runnables import RunnableConfig
from langchain_openai import ChatOpenAI
from app.core.settings import settings
from app.core.logger import setup_app_logger
from app.core.concurrency import get_semaphore, get_node_priority
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
import httpx
import time
from app.core.metrics import (
    NODE_TRUNCATION_TOTAL,
    LLM_CALL_DURATION_SECONDS,
    LLM_CALL_ERRORS_TOTAL,
)

logger = setup_app_logger("GraphConfig")

# ─── SUPPORTED PROVIDERS ───
# Supported: "nine_router" (default), "vllm" (self-hosted)
# Switch via LLM_PROVIDER env var. See settings.py for configuration.



# ─── SETTINGS FINGERPRINT (Cache Staleness Guard) ───
@lru_cache(maxsize=1)
def _get_settings_fingerprint() -> str:
    """
    Creates a short hash derived from all critical, mutable settings values.

    PURPOSE: Cache Staleness Fix.
    When any API key, model name, or token limit changes (e.g. via env var
    rotation), this fingerprint changes automatically. Since all three cache
    dicts embed this fingerprint in their keys, stale entries simply become
    unreachable — they are never returned and new instances are created.
    This is a zero-TTL, zero-background-thread invalidation strategy.

    LIMITATION: This fingerprint is computed statically. Since `settings` are loaded
    once at startup, changes to environment variables during a running process will 
    not invalidate the cache. A process restart is required.
    """
    if settings.llm_provider == "vllm":
        raw = (
            f"vllm:{settings.vllm.api_key.get_secret_value()}"
            f"|{settings.vllm.model}"
        )
    else:  # nine_router - unchanged
        raw = (
            f"9router:{settings.nine_router.api_key}"
            f"|{settings.nine_router.tier1_fast_model}"
            f"|{settings.nine_router.tier2_balanced_model}"
            f"|{settings.nine_router.tier3_reasoning_model}"
        )
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


# ─── DYNAMIC TIERED LLM INSTANTIATION & CACHING ───
_LLM_INSTANCE_CACHE: Dict[str, BaseChatModel] = {}
_STRUCTURED_LLM_CACHE: Dict[str, Any] = {}
_BOUND_LLM_CACHE: Dict[str, Any] = {}





def _build_llm_cache_key(provider: str, model_name: str, api_key_str: Optional[str], temperature: Optional[float] = None) -> str:
    """
    Builds a deterministic, collision-resistant cache key.

    PURPOSE: Cache Lookup Mismatch Fix.
    Previously, get_structured_llm() re-located its base_key by iterating
    _LLM_INSTANCE_CACHE with an identity check (v is base_llm), which could
    silently fall back to "default" and cause schema-level cache collisions.

    This helper is now called by BOTH get_llm_instance() and get_structured_llm()
    with the same resolved (provider, model_name, api_key_str) arguments,
    guaranteeing that the key is always identical between the two functions.

    Components:
    - provider + model_name : human-readable tier identity
    - api_hash (12 chars)   : prevents key re-use across different API keys
    - settings_fp (12 chars): invalidates the key when any config changes
    """
    api_hash = hashlib.sha256(api_key_str.encode("utf-8")).hexdigest()[:12] if api_key_str else "no_key"
    settings_fp = _get_settings_fingerprint()
    temp_str = f"_{temperature}" if temperature is not None else ""
    return f"{provider}_{model_name}_{api_hash}_{settings_fp}{temp_str}"


def _resolve_provider_and_key(config: RunnableConfig = None):
    """
    Shared resolution logic for provider, provider_cfg, api_key_str, and model
    name per tier. Extracted to avoid duplication between get_llm_instance()
    and get_structured_llm().
    """
    if settings.llm_provider == "vllm":
        provider_cfg = settings.vllm
        api_key_str = provider_cfg.api_key.get_secret_value()
        return "vllm", provider_cfg, api_key_str

    # Existing 9Router branch
    provider = "9router"
    provider_cfg = settings.nine_router
    api_key_str = provider_cfg.api_key.get_secret_value() if provider_cfg.api_key else None

    return provider, provider_cfg, api_key_str


def _resolve_tier_model_and_temp(tier: int, provider_cfg, temperature: float | None) -> tuple[str, float]:
    # VllmSettings: has "model" attribute (base model) - tier models can be empty
    if hasattr(provider_cfg, 'model'):
        tier_model = {
            1: provider_cfg.tier1_fast_model or provider_cfg.model,
            2: provider_cfg.tier2_balanced_model or provider_cfg.model,
            3: provider_cfg.tier3_reasoning_model or provider_cfg.model,
        }.get(tier, provider_cfg.model)
        default_temp = {
            1: provider_cfg.tier1_temperature,
            2: provider_cfg.tier2_temperature,
            3: provider_cfg.tier3_temperature,
        }.get(tier, 0.3)
        return tier_model, temperature if temperature is not None else default_temp

    # Existing NineRouterSettings logic
    if tier == 1:
        return provider_cfg.tier1_fast_model, temperature if temperature is not None else getattr(provider_cfg, "tier1_temperature", 0.0)
    elif tier == 2:
        return provider_cfg.tier2_balanced_model, temperature if temperature is not None else getattr(provider_cfg, "tier2_temperature", 0.3)
    else:
        return provider_cfg.tier3_reasoning_model, temperature if temperature is not None else getattr(provider_cfg, "tier3_temperature", 0.5)


def get_llm_instance(tier: int, config: RunnableConfig = None, temperature: float = None) -> BaseChatModel:
    """
    Dynamically instantiates and caches the LLM for the given tier.

    Supported providers: OpenAI (ChatOpenAI) and Anthropic (ChatAnthropic).
    From user-configurable: only `llm_provider` and `api_key`.
    From settings.py (system-controlled): model tiers, base_url, max_tokens.
    """
    provider, provider_cfg, api_key_str = _resolve_provider_and_key(config)

    # Resolve model name from settings — not from user input (security)
    model_name, temperature = _resolve_tier_model_and_temp(tier, provider_cfg, temperature)

    max_tokens = provider_cfg.max_completion_tokens
    base_url = getattr(provider_cfg, "base_url", None)

    cache_key = _build_llm_cache_key(provider, model_name, api_key_str, temperature)

    if cache_key not in _LLM_INSTANCE_CACHE:
        logger.info(f"==> [LLM Factory] Instantiating {provider.upper()} model: {model_name} (Tier {tier}, Temp {temperature})")
        extra_kwargs = {"extra_body": {"reasoning_effort": "none"}} if provider == "vllm" else {}
        _LLM_INSTANCE_CACHE[cache_key] = ChatOpenAI(
            model=model_name,
            api_key=api_key_str,
            base_url=base_url,
            max_completion_tokens=max_tokens,
            temperature=temperature,
            streaming=True,
            stream_usage=True,   # ISS-017: required for token usage in streaming mode
            max_retries=5,
            **extra_kwargs
        )

    return _LLM_INSTANCE_CACHE[cache_key]


def get_structured_llm(tier: int, schema: Any, config: RunnableConfig = None, temperature: float = None) -> Any:
    """
    Dynamically creates and caches structured output runnables.

    FIX (Cache Lookup Mismatch): Previously iterated _LLM_INSTANCE_CACHE with an
    identity check to find the base_key, which was fragile and could silently
    default to "default". Now calls _build_llm_cache_key() directly with the same
    resolved arguments as get_llm_instance(), guaranteeing key consistency.

    Both OpenAI and Anthropic use native Function Calling under the hood when
    .with_structured_output() is called, ensuring maximum schema compliance.
    """
    provider, provider_cfg, api_key_str = _resolve_provider_and_key(config)

    model_name, temperature = _resolve_tier_model_and_temp(tier, provider_cfg, temperature)

    schema_name = getattr(schema, "__name__", str(schema))
    base_key = _build_llm_cache_key(provider, model_name, api_key_str, temperature)
    cache_key = f"{base_key}_{schema_name}"

    if cache_key not in _STRUCTURED_LLM_CACHE:
        logger.info(f"==> [LLM Factory] Compiling structured output | Schema: {schema_name} | Model: {model_name} | Temp: {temperature}")
        base_llm = get_llm_instance(tier, config, temperature=temperature)
        _STRUCTURED_LLM_CACHE[cache_key] = base_llm.with_structured_output(schema)

    return _STRUCTURED_LLM_CACHE[cache_key]


# ─── CONCURRENCY & RETRY WRAPPER ───

@dataclasses.dataclass
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    tier: int = 1

@retry(
    retry=retry_if_exception_type((httpx.HTTPStatusError,)),
    wait=wait_exponential(multiplier=2, min=5, max=60),
    stop=stop_after_attempt(4),
    reraise=True,
)
async def invoke_llm_with_limit(
    tier: int,
    llm,
    messages: list,
    config: RunnableConfig = None,
    max_tokens_override: int = None,
    node_name: str = "unknown",
    task_index: int = 0,
):
    """
    Executes an LLM call subject to rate limits (retry on 429) and concurrency limits.
    Returns a tuple of (response, TokenUsage).

    ISS-013: Passes node_name + task_index to get_node_priority() so the
    PrioritySemaphore can schedule closer-to-completion nodes first (SRPT).
    ISS-017: stream_usage=True is now set at LLM instantiation time (get_llm_instance).
    """
    tier_str = str(tier)
    start_ts = time.perf_counter()
    sem = get_semaphore(tier)

    # ISS-013: Compute SRPT priority and use priority-aware acquire()
    priority = get_node_priority(node_name, task_index)
    async with sem.acquire(priority=priority):
        invoke_kwargs = {}
        if max_tokens_override is not None:
            invoke_kwargs["max_tokens"] = max_tokens_override

        try:
            response = await llm.ainvoke(messages, config, **invoke_kwargs)
        except Exception as exc:
            elapsed = time.perf_counter() - start_ts
            LLM_CALL_DURATION_SECONDS.labels(node_name=node_name, tier=tier_str, status="error").observe(elapsed)
            LLM_CALL_ERRORS_TOTAL.labels(node_name=node_name, tier=tier_str, error_type=type(exc).__name__).inc()
            raise

        elapsed = time.perf_counter() - start_ts

        # ─── DETECT TRUNCATION (finish_reason = "length") ───
        finish_reason = None
        if hasattr(response, "response_metadata"):
            finish_reason = (
                response.response_metadata.get("finish_reason")
                or response.response_metadata.get("stop_reason")  # Anthropic uses "stop_reason"
            )

        is_truncated = finish_reason in ("length", "max_tokens")
        LLM_CALL_DURATION_SECONDS.labels(
            node_name=node_name,
            tier=tier_str,
            status="truncated" if is_truncated else "ok",
        ).observe(elapsed)

        if is_truncated:
            NODE_TRUNCATION_TOTAL.labels(node_name=node_name, tier=tier_str).inc()
            logger.warning(
                f"⚠️ [TRUNCATION] node={node_name} | tier={tier} | "
                f"finish_reason={finish_reason} | "
                f"max_tokens_override={max_tokens_override} — "
                f"Output truncated! Consider increasing max_tokens_override."
            )

        usage = getattr(response, "usage_metadata", {}) or {}
        token_usage = TokenUsage(
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            tier=tier
        )
        return response, token_usage


# ─── BOUND LLM CACHING MECHANISM (O(1) OPTIMIZATION) ───

def _extract_api_key_from_llm(base_llm: BaseChatModel) -> str:
    """
    Extracts the raw API key string from a cached LLM instance for hashing.
    Handles both ChatOpenAI and ChatAnthropic attribute names.
    """
    for attr in ("openai_api_key", "anthropic_api_key", "api_key"):
        key = getattr(base_llm, attr, None)
        if key is not None:
            return key.get_secret_value() if hasattr(key, "get_secret_value") else str(key)
    return "unknown"


def clear_bound_llm_cache() -> None:
    """
    ISS-023 FIX: Invalidates cached tool-bound LLMs (e.g. after DevGraph MCP reset
    or dynamic tool reload) so agents never hold stale/empty tool schemas.
    """
    _BOUND_LLM_CACHE.clear()


def get_cached_bound_llm(domain: str, base_llm: BaseChatModel) -> BaseChatModel:
    """
    Retrieves a cached, tool-bound LLM specific to the requested domain.
    If it does not exist, fetches ONLY the specific tools for that domain in O(1)
    from the registry, binds them, and caches the resulting runnable.

    FIX (Cache Key Conflict): Previously used only `domain + model_name` as the
    cache key. In multi-tenant environments, two requests with different API keys
    but the same model would share a single cached bound LLM — a security and
    correctness hazard. The key now includes:
    - api_hash: prevents cross-tenant leakage
    - settings_fp: invalidates cache after key rotation or config changes
    - tool_names_fp (ISS-023): prevents permanently caching an incomplete/empty tool
      binding if invoked before MCP initialization completes.
    """
    from app.mcp.tool_registry import get_tools_by_domain
    domain_tools = get_tools_by_domain(domain)
    tool_names_fp = ",".join(sorted(t.name for t in domain_tools)) or "none"

    model_name = getattr(base_llm, "model_name", None) or getattr(base_llm, "model", "default")
    api_key_raw = _extract_api_key_from_llm(base_llm)
    api_hash = hashlib.sha256(api_key_raw.encode()).hexdigest()[:12]
    settings_fp = _get_settings_fingerprint()
    cache_key = f"{domain}_{model_name}_{api_hash}_{settings_fp}_{tool_names_fp}"

    if cache_key not in _BOUND_LLM_CACHE:
        logger.info(
            f"==> [Tool Binder] Compiling and caching tools for domain: '{domain}' "
            f"on {model_name} | tools=[{tool_names_fp}]"
        )
        if domain_tools:
            _BOUND_LLM_CACHE[cache_key] = base_llm.bind_tools(domain_tools)
        else:
            _BOUND_LLM_CACHE[cache_key] = base_llm

    return _BOUND_LLM_CACHE[cache_key]
