"""Local conversation identity, independent of prompt-cache markers or transport."""

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import UUID

from tavern.chatgpt import API_ROOT
from tavern.chatgpt.models import native_tool_names
from tavern.core.cache_policy import endpoint, fingerprint, shares_editor_cloud_prefix
from tavern.scripting.sent_breakpoints import SentBreakpoints

if TYPE_CHECKING:
    from tavern.core.models import Settings


def connection_origin(settings, key: str | None = None) -> dict:
    """Stable recipient identity for grants, consultation recovery and cumulative usage."""
    if settings.auth_mode == "chatgpt_subscription":
        return {
            "api": "responses",
            "model": settings.model,
            "endpoint": "https://api.openai.com/v1/responses",
            "credential": fingerprint(
                ["chatgpt_subscription", settings.chatgpt_account_id, settings._auth_generation]
            ),
        }
    key = key if key is not None else settings.api_key or os.environ.get("TAVERN_API_KEY", "")
    return {
        "api": settings.api_mode,
        "model": settings.model,
        "endpoint": endpoint(
            settings.base_url, settings.api_mode, settings.model, api_path=settings.api_path
        ),
        "credential": fingerprint(["openai_api_key", key])
        if settings.auth_mode == "openai_api_key"
        else fingerprint(key),
        # Preserve the pre-experiment identity of official flat API connections.
        **({"tool_format": "functions-v1"} if settings.auth_mode == "openai_api_key" else {}),
    }


def compatible_connection_origins(settings: "Settings") -> Iterator[dict]:
    """Current recipient first, then pre-split identities for ownership checks only."""
    origin = connection_origin(settings)
    yield origin
    # Earlier builds hashed the active tool format into grants, consultation
    # progress and cache totals. The switch may already have changed. Recreate
    # only the two historical tags, keeping the actual credential and endpoint.
    # Native replay, routing and checkpoints must still use response_origin.
    if settings.auth_mode == "chatgpt_subscription":
        group = "namespace"
    elif settings.auth_mode == "openai_api_key" and origin["endpoint"] == f"{API_ROOT}/responses":
        group = "flat"
    else:
        return
    for version in ("text-v1", "text-v2"):
        yield {**origin, "tool_format": f"{group}-{version}"}


def response_origin(settings, key: str | None = None) -> dict:
    """Also bind native items and checkpoints to their actual call/output format."""
    origin = connection_origin(settings, key)
    # Incompatible replay must discard the whole native exchange. It must
    # never pair a former custom call with a function result after opting out.
    if text_tools := native_tool_names(settings):
        group = "namespace" if settings.auth_mode == "chatgpt_subscription" else "flat"
        version = "text-v2" if "write_story" in text_tools else "text-v1"
        origin["tool_format"] = f"{group}-{version}"
    return origin


@dataclass
class ProviderRequestContext:
    session_id: str
    turn_id: str
    window_id: str
    device_id: str
    routing: dict = field(default_factory=dict)
    diagnostics: dict = field(default_factory=dict)
    sent_breakpoints: SentBreakpoints | None = field(default=None, repr=False, compare=False)

    cache_key: str | None = None

    def __post_init__(self):
        self.session_id = str(UUID(self.session_id))

    def bind(self, origin):
        owner = fingerprint([origin, self.session_id, self.turn_id])
        if self.routing.get("owner") != owner:
            self.routing = {"owner": owner}

    def headers(self, api):
        if api == "anthropic":
            return {"X-Claude-Code-Session-Id": self.session_id}
        if api == "responses":
            result = {"session-id": self.session_id, "thread-id": self.session_id}
            if self.routing.get("turn_state"):
                result["x-codex-turn-state"] = self.routing["turn_state"]
            return result
        return {}

    def apply(self, body, settings):
        if settings.api_mode == "anthropic":
            metadata = body.setdefault("metadata", {})
            if isinstance(metadata, dict):
                custom = settings.cache.request.get("metadata", {})
                user_id = custom.get("user_id") if isinstance(custom, dict) else None
                metadata.setdefault(
                    "user_id",
                    user_id
                    if user_id is not None
                    else json.dumps(
                        {
                            "device_id": self.device_id,
                            "account_uuid": "",
                            "session_id": self.session_id,
                        },
                        separators=(",", ":"),
                    ),
                )
        elif settings.api_mode == "responses":
            if settings.auth_mode == "openai_api_key" and settings.cache.mode == "cloud":
                # Cloud mode explicitly leaves saved custom JSON inactive.
                key = (
                    fingerprint(["card_author", self.device_id])
                    if shares_editor_cloud_prefix(settings)
                    else self.cache_key or self.session_id
                )
                body.setdefault("prompt_cache_key", key)
                return
            body.setdefault(
                "prompt_cache_key",
                settings.cache.request.get(
                    "prompt_cache_key", settings.prompt_cache_key or self.cache_key or self.session_id
                ),
            )

    def receive(self, api, headers):
        # Codex pins the first routing state for the logical turn. Later responses
        # must not silently replace it, including after a local context rollover.
        if api == "responses" and headers.get("x-codex-turn-state"):
            self.routing.setdefault("turn_state", headers["x-codex-turn-state"])

    def identity_rejection(self, api, payload):
        if api not in ("anthropic", "responses"):
            return False
        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        text = (
            str(error.get("message", "")) + " " + str(error.get("param", ""))
            if isinstance(error, dict)
            else str(error)
        ).lower()
        fields = (
            ("metadata", "user_id", "x-claude-code-session-id")
            if api == "anthropic"
            else ("prompt_cache_key", "session-id", "thread-id", "x-codex-turn-state")
        )
        return any(field in text for field in fields)

    def saved(self):
        return {"turn_id": self.turn_id, "routing": dict(self.routing)}

    def audit(self):
        state = self.routing.get("turn_state")
        return {
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "window_id": self.window_id,
            "turn_state_present": bool(state),
            "turn_state_sha256": fingerprint(state) if state else None,
            **self.diagnostics,
        }


def identity_headers(headers):
    """Allowlist only; never copy authentication or opaque routing tokens to logs."""
    allowed = {"x-claude-code-session-id", "session-id", "thread-id"}
    return {key.lower(): value for key, value in headers.items() if key.lower() in allowed}


def configure_operation(provider, context, event, purpose):
    """Also used for injected providers, so test and production lifecycles agree."""
    provider.request_context = context
    provider.operation_purpose = purpose
    if hasattr(provider, "settings") and hasattr(provider, "key"):
        context.bind(response_origin(provider.settings, provider.key))
    provider.response_capture = lambda record: event("provider_response", {"purpose": purpose, **record})
    provider.failed_usage_capture = lambda payload: event("usage", {"purpose": purpose, **payload})
