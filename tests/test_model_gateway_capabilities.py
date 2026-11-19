"""Capability resolution, gateway catalogs, and OpenAI-compatible loading."""

from types import SimpleNamespace

from mobilerun.agent.providers import model_capabilities as module
from mobilerun.agent.providers.model_capabilities import (
    DEFAULT_OPENAI_COMPATIBLE_CONTEXT_WINDOW,
    ModelCapabilities,
    capabilities_from_catalog_entry,
    clear_gateway_catalog_cache,
    fetch_gateway_catalog,
    resolve_model_capabilities,
)
from mobilerun.agent.utils.llm_picker import load_llm
from mobilerun.config_manager.config_manager import LLMProfile
from mobilerun.macro.recovery_agent import ScopedRecoveryAgent

MAGPIE_ENTRY = {
    "id": "zcode/GLM-5.3-Flash",
    "context_length": 1000000,
    "max_output_tokens": 128000,
    "modalities": {"input": ["text", "image"], "output": ["text"]},
    "tool_call": True,
    "supported_parameters": ["tools", "tool_choice", "reasoning"],
}


def catalog_response(entries):
    def fake_get(url, headers=None, timeout=None):
        assert url.endswith("/models")
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"data": entries},
        )

    return fake_get


def setup_function():
    clear_gateway_catalog_cache()


def teardown_function():
    clear_gateway_catalog_cache()


def test_zai_catalog_offers_verified_flash_model():
    from mobilerun.agent.providers.registry import (
        list_models_for_variant,
        normalize_model_id_for_variant,
    )

    assert "glm-5.3-flash" in list_models_for_variant("zai", "api_key")
    assert "glm-5.3-flash" in list_models_for_variant("zai", "coding_api")
    for family, mode, model in [
        ("zai", "api_key", "glm-5.3-flash"),
        ("zai", "coding_api", "glm-5.3-flash"),
        ("openai_like", "api_key", "zcode/GLM-5.3-Flash"),
        ("openai_like", "api_key", "group/mobilerun"),
    ]:
        assert normalize_model_id_for_variant(family, mode, model) == model


def test_static_catalog_and_explicit_overrides():
    verified = resolve_model_capabilities("glm-5.3-flash", provider_family="zai")
    assert verified == ModelCapabilities(
        context_window=1_000_000,
        supports_images=True,
        supports_native_tools=True,
        source="static:z.ai-docs",
    )

    explicit = resolve_model_capabilities(
        "glm-5.3-flash",
        provider_family="zai",
        explicit={"context_window": 64000, "supports_images": False},
    )
    assert explicit.context_window == 64000
    assert not explicit.supports_images
    assert explicit.source.endswith("+explicit")

    unknown = resolve_model_capabilities("totally-unknown-model")
    assert unknown.context_window == DEFAULT_OPENAI_COMPATIBLE_CONTEXT_WINDOW
    assert not unknown.supports_images
    assert not unknown.supports_native_tools


def test_catalog_entry_parse():
    parsed = capabilities_from_catalog_entry(MAGPIE_ENTRY)
    assert parsed == {
        "context_window": 1000000,
        "supports_images": True,
        "supports_native_tools": True,
        "source": "gateway-catalog",
    }
    assert capabilities_from_catalog_entry({"id": ""}) is None
    assert capabilities_from_catalog_entry("nope") is None
    text_only = capabilities_from_catalog_entry({"id": "x", "context_length": 8192})
    assert text_only["context_window"] == 8192
    assert not text_only["supports_images"]


def test_gateway_catalog_fetch_and_failure_cache(monkeypatch):
    calls = []

    def counting_get(url, headers=None, timeout=None):
        calls.append(url)
        return catalog_response([MAGPIE_ENTRY])(url, headers, timeout)

    monkeypatch.setattr(module.httpx, "get", counting_get)
    catalog = fetch_gateway_catalog("http://127.0.0.1:3425/v1")
    assert catalog["zcode/GLM-5.3-Flash"]["supports_images"] is True
    fetch_gateway_catalog("http://127.0.0.1:3425/v1")
    assert calls == ["http://127.0.0.1:3425/v1/models"]

    def boom(*args, **kwargs):
        raise OSError("down")

    monkeypatch.setattr(module.httpx, "get", boom)
    assert fetch_gateway_catalog("http://127.0.0.1:3426/v1") == {}
    assert fetch_gateway_catalog("http://127.0.0.1:3426/v1") == {}
    clear_gateway_catalog_cache()
    monkeypatch.setattr(module.httpx, "get", counting_get)
    assert "zcode/GLM-5.3-Flash" in fetch_gateway_catalog("http://127.0.0.1:3426/v1")


def test_load_llm_applies_gateway_metadata(monkeypatch):
    entry = dict(MAGPIE_ENTRY, id="gateway-only/Big-Vision")
    monkeypatch.setattr(module.httpx, "get", catalog_response([entry]))
    llm = load_llm(
        "OpenAILike",
        model="gateway-only/Big-Vision",
        api_base="http://127.0.0.1:3425/v1",
        is_chat_model=True,
    )
    assert llm.metadata.context_window == 1_000_000
    assert llm.metadata.is_function_calling_model is True
    assert llm.supports_native_tool_calls is True
    assert llm.native_tool_api == "chat_completions"

    from mobilerun.agent.fast_agent.native_tools import native_tool_kwargs

    kwargs = native_tool_kwargs(llm, [{"name": "t", "description": "d", "parameters": {}}], True)
    assert kwargs["tool_choice"] == "auto"
    assert kwargs["tools"][0]["type"] == "function"


def test_load_llm_unknown_model_uses_high_default_without_gateway(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("remote vendor catalogs must not be fetched")

    monkeypatch.setattr(module.httpx, "get", forbidden)
    llm = load_llm(
        "OpenAILike",
        model="some-vendor/unknown",
        api_base="https://api.example.com/v1",
        api_key="stub",
        is_chat_model=True,
    )
    assert llm.metadata.context_window == DEFAULT_OPENAI_COMPATIBLE_CONTEXT_WINDOW
    assert not getattr(llm, "supports_native_tool_calls", False)
    assert llm.metadata.is_function_calling_model is False

    pinned = load_llm(
        "OpenAILike",
        model="some-vendor/unknown",
        api_base="https://api.example.com/v1",
        api_key="stub",
        is_chat_model=True,
        context_window=4096,
    )
    assert pinned.metadata.context_window == 4096


def test_zai_flash_profile_loads_static_capabilities_without_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("static catalog should answer without network")

    monkeypatch.setattr(module.httpx, "get", forbidden)
    profile = LLMProfile(
        provider="OpenAILike",
        model="glm-5.3-flash",
        provider_family="zai",
        api_base="https://api.z.ai/api/paas/v4",
        kwargs={"is_chat_model": True},
    )
    kwargs = profile.to_load_llm_kwargs()
    assert kwargs["provider_family"] == "zai"
    llm = load_llm(profile.provider, **kwargs)
    assert llm.metadata.context_window == 1_000_000
    assert llm.supports_native_tool_calls is True


class _Profile(SimpleNamespace):
    pass


def _agent_with_profile(monkeypatch, profile):
    from mobilerun.config_manager.loader import ConfigLoader

    monkeypatch.setattr(
        ConfigLoader, "load", lambda path: SimpleNamespace(llm_profiles={"fast_agent": profile})
    )
    player = SimpleNamespace(provider=None, model=None, config_path="/tmp/none.yaml")
    return ScopedRecoveryAgent(player)


def test_recovery_image_gate_follows_capabilities(monkeypatch):
    clear_gateway_catalog_cache()
    monkeypatch.setattr(module.httpx, "get", catalog_response([MAGPIE_ENTRY]))
    magpie = _agent_with_profile(
        monkeypatch,
        _Profile(
            provider="OpenAILike",
            model="zcode/GLM-5.3-Flash",
            provider_family="openai_like",
            kwargs={},
            api_base="http://127.0.0.1:3425/v1",
            base_url=None,
        ),
    )
    assert magpie._supports_images() is True

    zai = _agent_with_profile(
        monkeypatch,
        _Profile(
            provider="OpenAILike",
            model="glm-5.3-flash",
            provider_family="zai",
            kwargs={},
            api_base="https://api.z.ai/api/paas/v4",
            base_url=None,
        ),
    )
    assert zai._supports_images() is True

    unknown = _agent_with_profile(
        monkeypatch,
        _Profile(
            provider="OpenAILike",
            model="some-vendor/text-only",
            provider_family="openai_like",
            kwargs={},
            api_base=None,
            base_url=None,
        ),
    )
    assert unknown._supports_images() is False

    explicit = _agent_with_profile(
        monkeypatch,
        _Profile(
            provider="OpenAILike",
            model="some-vendor/text-only",
            provider_family="openai_like",
            kwargs={"supports_images": True},
            api_base=None,
            base_url=None,
        ),
    )
    assert explicit._supports_images() is True

    deepseek = _agent_with_profile(
        monkeypatch,
        _Profile(
            provider="DeepSeek",
            model="deepseek-chat",
            provider_family=None,
            kwargs={},
            api_base=None,
            base_url=None,
        ),
    )
    assert deepseek._supports_images() is False
