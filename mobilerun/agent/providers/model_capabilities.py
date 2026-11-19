"""Model capability resolution for OpenAI-compatible transports.

Generic compatible endpoints (OpenAI Compatible, ZAI, gateways such as Magpie)
do not advertise per-model capabilities through the runtime class alone. This
module resolves them from, in order of precedence:

1. explicit profile kwargs (``context_window``, ``supports_images``,
   ``native_tool_calling``);
2. a verified static catalog (primary-source model docs, or a locally
   observed gateway catalog);
3. a live gateway ``/v1/models`` catalog (best effort, short timeout);
4. conservative defaults.

The llama-index default context window for unknown OpenAI-compatible models is
3900 tokens, which misrepresents modern endpoints and misleads both history
management and usage reporting. The default here is far higher; explicit
configuration always wins.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

DEFAULT_OPENAI_COMPATIBLE_CONTEXT_WINDOW = 131_072
_GATEWAY_TIMEOUT_SECONDS = 2.0
_GATEWAY_FAILURE_TTL_SECONDS = 30.0

# Entries verified against primary sources. Do not add guesses here:
# - glm-5.3-flash: official Z.AI model docs (1M context, image input,
#   function calling with tool_choice=auto).
# - zcode/GLM-5.3-Flash: the local Magpie gateway catalog observed via a
#   read-only /v1/models request (1M context, image input, tool_call).
STATIC_MODEL_CAPABILITIES: Dict[str, Dict[str, Any]] = {
    "glm-5.3-flash": {
        "context_window": 1_000_000,
        "supports_images": True,
        "supports_native_tools": True,
        "source": "static:z.ai-docs",
    },
    "zcode/GLM-5.3-Flash": {
        "context_window": 1_000_000,
        "supports_images": True,
        "supports_native_tools": True,
        "source": "static:magpie-catalog",
    },
}

# Capability knobs that profiles may set under ``kwargs`` but that no LLM
# constructor accepts; they are consumed before construction.
CAPABILITY_KWARGS = ("supports_images", "native_tool_calling")


@dataclass(frozen=True)
class ModelCapabilities:
    context_window: int
    supports_images: bool
    supports_native_tools: bool
    source: str


def capabilities_from_catalog_entry(entry: Any) -> Optional[Dict[str, Any]]:
    """Normalize one gateway ``/v1/models`` entry into capability fields."""
    if not isinstance(entry, dict):
        return None
    model_id = str(entry.get("id") or "").strip()
    if not model_id:
        return None
    context = entry.get("context_length", entry.get("context_window"))
    modalities = entry.get("modalities") or {}
    image_input = (
        "image" in (modalities.get("input") or []) if isinstance(modalities, dict) else False
    )
    tools = bool(entry.get("tool_call")) or "tools" in (entry.get("supported_parameters") or [])
    capabilities: Dict[str, Any] = {"source": "gateway-catalog"}
    if isinstance(context, int) and context > 0:
        capabilities["context_window"] = context
    capabilities["supports_images"] = bool(image_input)
    capabilities["supports_native_tools"] = bool(tools)
    return capabilities


def fetch_gateway_catalog(
    base_url: str,
    gateway_token: Optional[str] = None,
    timeout_seconds: float = _GATEWAY_TIMEOUT_SECONDS,
) -> Dict[str, Dict[str, Any]]:
    """Fetch a gateway's ``/v1/models`` catalog as capability entries.

    Best effort: any failure returns an empty mapping so model loading never
    depends on the gateway being up. Successful catalogs are cached for the
    process lifetime; failures are negatively cached briefly so a down local
    gateway does not stall every model load.
    """
    if not base_url:
        return {}
    root = base_url.rstrip("/")
    if root.endswith("/models"):
        root = root[: -len("/models")]
    cache_key = root
    cached = _GATEWAY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    failed_at = _GATEWAY_FAILURES.get(cache_key)
    if failed_at is not None and time.monotonic() - failed_at < _GATEWAY_FAILURE_TTL_SECONDS:
        return {}
    headers = {}
    if gateway_token:
        headers["authorization"] = f"Bearer {gateway_token}"
    # A base URL may already include the API version segment (…/v1) or be the
    # bare gateway address; both spellings must resolve the catalog.
    if root.rsplit("/", 1)[-1] in {"v1", "v2", "v3", "v4"}:
        candidates = [f"{root}/models"]
    else:
        candidates = [f"{root}/v1/models", f"{root}/models"]
    payload = None
    for url in candidates:
        try:
            response = httpx.get(url, headers=headers, timeout=timeout_seconds)
            response.raise_for_status()
            payload = response.json()
            break
        except Exception as exc:
            logger.debug("Gateway model catalog unavailable at %s: %s", url, exc)
    if payload is None:
        _GATEWAY_FAILURES[cache_key] = time.monotonic()
        return {}
    catalog: Dict[str, Dict[str, Any]] = {}
    for entry in (payload or {}).get("data") or []:
        capabilities = capabilities_from_catalog_entry(entry)
        if capabilities:
            catalog[str(entry["id"])] = capabilities
    _GATEWAY_CACHE[cache_key] = catalog
    logger.debug("Gateway model catalog loaded from %s: %s entries", root, len(catalog))
    return catalog


_GATEWAY_CACHE: Dict[str, Dict[str, Any]] = {}
_GATEWAY_FAILURES: Dict[str, float] = {}


def clear_gateway_catalog_cache() -> None:
    _GATEWAY_CACHE.clear()
    _GATEWAY_FAILURES.clear()


def resolve_model_capabilities(
    model: str,
    *,
    provider_family: Optional[str] = None,
    explicit: Optional[Dict[str, Any]] = None,
    gateway_catalog: Optional[Dict[str, Dict[str, Any]]] = None,
    api_base: Optional[str] = None,
    gateway_token: Optional[str] = None,
) -> ModelCapabilities:
    """Resolve capabilities for one model id.

    ``gateway_catalog`` may be pre-fetched by the caller; when omitted and the
    model is not in the static catalog, a generic compatible endpoint's
    catalog is fetched once from ``api_base``.
    """
    resolved: Dict[str, Any] = {
        "context_window": DEFAULT_OPENAI_COMPATIBLE_CONTEXT_WINDOW,
        "supports_images": False,
        "supports_native_tools": False,
        "source": "default",
    }

    static = STATIC_MODEL_CAPABILITIES.get(model)
    if static:
        resolved.update({key: value for key, value in static.items() if key in resolved})
        resolved["source"] = str(static.get("source", "static"))
    elif (
        gateway_catalog is None
        and provider_family in (None, "openai_like", "zai")
        and api_base
        and _is_local_gateway(api_base)
    ):
        # Discovery is reserved for local gateways (Magpie, LM Studio, ...):
        # loopback requests are instant when refused, and remote vendors must
        # not gain a per-load stall for metadata we cannot verify anyway.
        gateway_catalog = fetch_gateway_catalog(api_base, gateway_token=gateway_token)

    if static is None and gateway_catalog:
        entry = gateway_catalog.get(model)
        if entry:
            resolved.update({key: value for key, value in entry.items() if key in resolved})
            resolved["source"] = str(entry.get("source", "gateway-catalog"))

    for key, value in (explicit or {}).items():
        if key in resolved and value is not None:
            resolved[key] = value
            resolved["source"] = f"{resolved['source']}+explicit"

    return ModelCapabilities(
        context_window=int(resolved["context_window"]),
        supports_images=bool(resolved["supports_images"]),
        supports_native_tools=bool(resolved["supports_native_tools"]),
        source=str(resolved["source"]),
    )


def _is_local_gateway(base_url: str) -> bool:
    try:
        host = (urlsplit(base_url).hostname or "").lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def gateway_catalog_timestamp() -> float:
    return time.time()


def catalog_summary(catalog: Dict[str, Dict[str, Any]]) -> str:
    return json.dumps(sorted(catalog), ensure_ascii=False)
