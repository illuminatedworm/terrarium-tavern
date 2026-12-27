"""Advertised ordinary API tiers must compile into the matching wire protocol."""

import json

import httpx
import pytest
from google.genai import types as genai_types

from tavern.application.api import create_app
from tavern.scripting.reasoning import anthropic_thinking, gemini_thinking, reasoning_capabilities
from tests.backend.test_unified_cache import config, provider, reply


@pytest.mark.parametrize(
    "api,model,levels",
    [
        ("chat_completions", "relay-alias", ["none", "minimal", "low", "medium", "high", "xhigh", "max"]),
        ("responses", "gemini-3.8-flash", ["none", "minimal", "low", "medium", "high", "xhigh", "max"]),
        ("anthropic", "claude-opus-4-6", ["none", "low", "medium", "high", "max"]),
        ("anthropic", "claude-opus-5-5", ["low", "medium", "high", "xhigh", "max"]),
        ("anthropic", "claude-sonnet-4-5", ["none"]),
        ("gemini", "gemini-3.8-flash-high", ["low", "medium", "high"]),
        ("gemini", "gemini-3.1-flash-lite-image", ["minimal", "high"]),
        ("gemini", "gemini-2.5-flash-lite", ["none", "low", "medium", "high", "xhigh"]),
        ("chat_completions", "gemini-2.5-flash", ["none", "low", "medium", "high"]),
    ],
)
async def test_advertised_tiers_compile_without_aliasing(api, model, levels):
    details = reasoning_capabilities(api, model)
    assert [item["effort"] for item in details["supported_reasoning_levels"]] == levels
    cfg = config(api)
    cfg.model = model
    for effort in ["default", *levels]:
        cfg.reasoning_effort = effort

        def route(request):
            body = json.loads(request.content)
            keys = {"thinking", "output_config", "reasoning", "reasoning_effort", "budget_tokens"}
            sent = {key: body[key] for key in keys & body.keys()}
            if effort == "default":
                assert sent == {}
                assert "thinkingConfig" not in body.get("generationConfig", {})
            elif api == "responses":
                assert sent == {"reasoning": {"effort": effort}}
            elif api == "chat_completions":
                assert sent == {"reasoning_effort": effort}
            elif api == "anthropic":
                if effort == "none":
                    assert sent == {"thinking": {"type": "disabled"}}
                else:
                    assert sent == {"output_config": {"effort": effort}, "thinking": {"type": "adaptive"}}
            else:
                assert sent == {}
                thinking = genai_types.ThinkingConfig.model_validate(
                    body["generationConfig"]["thinkingConfig"]
                ).model_dump(by_alias=True, exclude_none=True)
                if not model.startswith("gemini-2.5"):
                    assert thinking == {"thinkingLevel": effort.upper(), "includeThoughts": True}
                else:
                    expected = {
                        "none": 0,
                        "low": 1024,
                        "medium": 4096,
                        "high": 8192,
                        "xhigh": 16384,
                    }
                    assert thinking == {"thinkingBudget": expected[effort], "includeThoughts": True}
            return httpx.Response(200, json=reply(api))

        async with provider(cfg, route) as transport:
            await transport.chat_complete([{"role": "user", "content": "hello"}])


async def test_chat_completions_can_use_nested_reasoning_instead_of_flat_effort():
    cfg = config("chat_completions", reasoning_effort="medium", reasoning_format="reasoning")

    def route(request):
        body = json.loads(request.content)
        assert body["reasoning"] == {"effort": "medium"}
        assert "reasoning_effort" not in body
        assert "thinking" not in body and "output_config" not in body
        return httpx.Response(200, json=reply("chat_completions"))

    async with provider(cfg, route) as transport:
        await transport.chat_complete([{"role": "user", "content": "hello"}])


async def test_opus_45_sends_effort_without_adaptive_thinking():
    cfg = config("anthropic", reasoning_effort="high", reply_tokens=8192)
    cfg.model = "claude-opus-4-5"

    def route(request):
        body = json.loads(request.content)
        assert body["output_config"] == {"effort": "high"}
        assert "thinking" not in body and "budget_tokens" not in body
        return httpx.Response(200, json=reply("anthropic"))

    async with provider(cfg, route) as transport:
        await transport.chat_complete([{"role": "user", "content": "hello"}])


@pytest.mark.parametrize(
    "api,model,effort,error",
    [
        ("anthropic", "claude-sonnet-4-5", "high", "不支持文字思考档位"),
        ("gemini", "gemini-3.8-flash", "none", "不支持关闭思考"),
    ],
)
async def test_unsupported_effort_fails_before_sending(api, model, effort, error):
    cfg = config(api, reasoning_effort=effort)
    cfg.model = model

    def route(request):
        pytest.fail("Unsupported effort must not make a paid request")

    async with provider(cfg, route) as transport:
        with pytest.raises(ValueError, match=error):
            await transport.chat_complete([{"role": "user", "content": "hello"}])


@pytest.mark.parametrize(
    "model,effort",
    [
        ("gemini-3.8-flash", "minimal"),
        ("gemini-2.5-flash", "max"),
    ],
)
def test_invalid_native_gemini_tiers_report_actionable_errors(model, effort):
    with pytest.raises(ValueError, match="请选择默认或其他思考档位"):
        gemini_thinking(model, effort)


def test_saved_legacy_aliases_still_compile():
    assert anthropic_thinking("claude-opus-4-6", "xhigh")[1]["output_config"] == {"effort": "max"}
    assert anthropic_thinking("claude-opus-4-5", "minimal")[1]["output_config"] == {"effort": "low"}
    assert gemini_thinking("gemini-3.8-flash", "xhigh")["thinkingLevel"] == "HIGH"


async def test_capabilities_endpoint_is_local_and_does_not_write_settings(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    before = app.state.store.settings_document()

    async def no_provider_request(*args, **kwargs):
        pytest.fail("local capabilities must not contact a model provider")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_provider_request)
    # ASGITransport is invoked directly because provider HTTP is forbidden.
    async with httpx.ASGITransport(app=app) as transport:
        request = httpx.Request(
            "GET", "http://127.0.0.1/api/settings/reasoning?api_mode=gemini&model=gemini-3.8-flash"
        )
        response = await transport.handle_async_request(request)
        await response.aread()
    assert response.status_code == 200
    assert [item["effort"] for item in response.json()["supported_reasoning_levels"]] == [
        "low",
        "medium",
        "high",
    ]
    assert app.state.store.settings_document() == before
