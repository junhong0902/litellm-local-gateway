"""Claude Max subscription-first routing: helpers + CustomLogger for LiteLLM.
Mechanism assumptions verified against litellm v1.90.2 — see docs/litellm-1.90.2-verification.md."""
import threading
import time
from typing import Any, Dict, Optional

import litellm
from litellm.integrations.custom_logger import CustomLogger

OAUTH_TOKEN_PREFIX = "sk-ant-oat"
OAUTH_BETA = "oauth-2025-04-20"
SUBSCRIPTION_TAG = "subscription_oauth"
UNIFIED_OVERAGE_HEADER = "anthropic-ratelimit-unified-overage-status"
UNIFIED_HEADER_PREFIX = "anthropic-ratelimit-unified-"

CLASS_SUB_EXHAUSTED = "subscription_exhausted"
CLASS_GENERIC_429 = "generic_429"
CLASS_AUTH_ERROR = "auth_error"
CLASS_OTHER = "other"

# OpenAI reasoning models (gpt-terra/gpt-sol) reject max_output_tokens < 16. The
# Claude Code /model validation probe sends max_tokens: 1, which LiteLLM maps to
# max_output_tokens: 1 → OpenAI 400. Clamp the token budget up to this floor for
# openai/ routes so the probe validates; real requests always send a larger budget.
OPENAI_MIN_MAX_TOKENS = 16
OPENAI_MAX_TOKEN_KEYS = ("max_tokens", "max_completion_tokens", "max_output_tokens")


def header_get(headers: Any, name: str) -> Optional[str]:
    """Case-insensitive get; works on plain dict and httpx.Headers."""
    if headers is None:
        return None
    try:
        get = headers.get  # httpx.Headers is already case-insensitive
    except AttributeError:
        return None
    val = get(name)
    if val is not None:
        return val
    if isinstance(headers, dict):
        low = name.lower()
        for k, v in headers.items():
            if k.lower() == low:
                return v
    return None


def has_unified_headers(headers: Any) -> bool:
    try:
        keys = headers.keys()
    except AttributeError:
        return False
    return any(str(k).lower().startswith(UNIFIED_HEADER_PREFIX) for k in keys)


def classify_exception(status_code: Optional[int], headers: Any) -> str:
    if status_code == 429:
        if header_get(headers, UNIFIED_OVERAGE_HEADER) == "rejected":
            return CLASS_SUB_EXHAUSTED
        if has_unified_headers(headers or {}):
            # subscription-side 429; treat as exhaustion for fallback purposes
            return CLASS_SUB_EXHAUSTED
        return CLASS_GENERIC_429
    if status_code in (401, 403):
        return CLASS_AUTH_ERROR
    return CLASS_OTHER


def find_oauth_token(extra_headers: Optional[Dict[str, str]]) -> Optional[str]:
    for k, v in (extra_headers or {}).items():
        if k.lower() == "authorization" and OAUTH_TOKEN_PREFIX in str(v):
            return v
    return None


def strip_oauth_extra_headers(extra_headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    """Return a NEW dict: drop OAuth Authorization; surgically remove the oauth beta
    token from anthropic-beta while keeping other betas."""
    out: Dict[str, str] = {}
    for k, v in (extra_headers or {}).items():
        kl = k.lower()
        if kl == "authorization" and OAUTH_TOKEN_PREFIX in str(v):
            continue
        if kl == "anthropic-beta":
            betas = [b.strip() for b in str(v).split(",")
                     if b.strip() and b.strip() != OAUTH_BETA]
            if betas:
                out[k] = ",".join(betas)
            continue
        out[k] = v
    return out


def is_subscription_deployment(kwargs: Dict[str, Any]) -> bool:
    return bool((kwargs.get("model_info") or {}).get(SUBSCRIPTION_TAG))


def is_openai_deployment(kwargs: Dict[str, Any]) -> bool:
    return str(kwargs.get("model") or "").startswith("openai/")


def clamp_openai_max_tokens(kwargs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """If an openai/ deployment carries a token budget below OpenAI's floor (16),
    return a NEW kwargs dict with each present budget key bumped up to the floor.
    Returns None when nothing needs clamping (so the hook can no-op)."""
    to_bump = {}
    for key in OPENAI_MAX_TOKEN_KEYS:
        val = kwargs.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val < OPENAI_MIN_MAX_TOKENS:
            to_bump[key] = OPENAI_MIN_MAX_TOKENS
    if not to_bump:
        return None
    new_kwargs = dict(kwargs)  # never mutate router-retained dicts
    new_kwargs.update(to_bump)
    return new_kwargs


def get_request_metadata(kwargs: Dict[str, Any]) -> Dict[str, Any]:
    return kwargs.get("litellm_metadata") or kwargs.get("metadata") or {}


def previous_subscription_leg(kwargs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for prev in reversed(get_request_metadata(kwargs).get("previous_models") or []):
        if (prev.get("model_info") or {}).get(SUBSCRIPTION_TAG):
            return prev
    return None


class ClassificationStore:
    """Bounded TTL map: litellm_trace_id -> 429 classification. Thread-safe."""

    def __init__(self, ttl_seconds: float = 600.0, max_entries: int = 2000,
                 time_fn=time.monotonic):
        self._ttl, self._max, self._now = ttl_seconds, max_entries, time_fn
        self._data: Dict[str, tuple] = {}
        self._lock = threading.Lock()

    def record(self, trace_id: str, classification: str) -> None:
        with self._lock:
            now = self._now()
            if len(self._data) >= self._max:
                cutoff = now - self._ttl
                self._data = {k: v for k, v in self._data.items() if v[1] >= cutoff}
                while len(self._data) >= self._max:
                    self._data.pop(min(self._data, key=lambda k: self._data[k][1]))
            self._data[trace_id] = (classification, now)

    def lookup(self, trace_id: str) -> Optional[str]:
        with self._lock:
            item = self._data.get(trace_id)
            if item is None or self._now() - item[1] > self._ttl:
                return None
            return item[0]


class SubscriptionFallbackHandler(CustomLogger):
    """opus-sub: require forwarded OAuth. Everything else: strip OAuth artifacts
    (DeepSeek routes are provider 'anthropic' and would otherwise receive it) and
    gate subscription->API fallback legs on the recorded 429 classification."""

    def __init__(self, store: Optional[ClassificationStore] = None,
                 block_fallback_on_auth_error: bool = True,      # D3
                 block_fallback_on_generic_429: bool = False):   # D2
        super().__init__()
        self.store = store or ClassificationStore()
        self.block_fallback_on_auth_error = block_fallback_on_auth_error
        self.block_fallback_on_generic_429 = block_fallback_on_generic_429

    async def async_pre_call_deployment_hook(self, kwargs: Dict[str, Any],
                                             call_type) -> Optional[dict]:
        psh = kwargs.get("provider_specific_header") or {}
        extra = dict(psh.get("extra_headers") or {})
        model = kwargs.get("model", "unknown")

        if is_subscription_deployment(kwargs):
            if find_oauth_token(extra) is None:
                # 400: no retry, no cooldown; router falls through to the API leg
                raise litellm.BadRequestError(
                    message="subscription_fallback: deployment requires "
                            "'Authorization: Bearer sk-ant-oat...' (Claude subscription "
                            "OAuth). Falling through to API-billed deployment.",
                    model=model, llm_provider="anthropic")
            return None  # native OAuth passthrough does the rest

        prev = previous_subscription_leg(kwargs)
        if prev is not None:
            cls = self.store.lookup(kwargs.get("litellm_trace_id") or "")
            print(f"subscription_fallback: fallback leg model={model} "
                  f"classification={cls}")
            if cls == CLASS_AUTH_ERROR and self.block_fallback_on_auth_error:
                raise litellm.AuthenticationError(
                    message="subscription_fallback: Claude subscription OAuth token "
                            "rejected upstream (401/403). Refusing silent fallback to "
                            "API billing - re-run `claude /login`.",
                    model=model, llm_provider="anthropic")
            if cls == CLASS_GENERIC_429 and self.block_fallback_on_generic_429:
                raise litellm.RateLimitError(
                    message="subscription_fallback: transient subscription 429; "
                            "retry shortly.",
                    model=model, llm_provider="anthropic")
            # CLASS_SUB_EXHAUSTED / CLASS_OTHER / None -> allow (D1 fail-open)

        has_oauth_beta = OAUTH_BETA in str(header_get(extra, "anthropic-beta") or "")
        needs_strip = find_oauth_token(extra) is not None or has_oauth_beta
        if not needs_strip:
            # Nothing to strip; still clamp the token floor for openai/ routes so the
            # Claude Code /model probe (max_tokens: 1) validates instead of 400ing.
            return clamp_openai_max_tokens(kwargs) if is_openai_deployment(kwargs) else None

        new_extra = strip_oauth_extra_headers(extra)
        kwargs = dict(kwargs)  # never mutate router-retained dicts
        if new_extra:
            kwargs["provider_specific_header"] = {**psh, "extra_headers": new_extra}
        else:
            kwargs.pop("provider_specific_header", None)
        if is_openai_deployment(kwargs):
            kwargs = clamp_openai_max_tokens(kwargs) or kwargs
        return kwargs

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        exc = kwargs.get("exception")
        if exc is None:
            return
        status = getattr(exc, "status_code", None)
        headers = (getattr(exc, "litellm_response_headers", None)
                   or getattr(exc, "headers", None) or {})
        trace_id = ((kwargs.get("litellm_params") or {}).get("litellm_trace_id")
                    or kwargs.get("litellm_trace_id"))
        if not trace_id:
            return
        cls = classify_exception(status, headers)
        if cls == CLASS_SUB_EXHAUSTED:
            print(f"subscription_fallback: SUBSCRIPTION EXHAUSTED trace={trace_id} "
                  f"5h={header_get(headers, 'anthropic-ratelimit-unified-5h-utilization')} "
                  f"7d={header_get(headers, 'anthropic-ratelimit-unified-7d-utilization')}")
        self.store.record(trace_id, cls)


subscription_fallback_handler = SubscriptionFallbackHandler()
