"""Account-advertised capabilities intersected with the direct Responses contract."""

import re
from typing import TYPE_CHECKING

from tavern.chatgpt import API_ROOT
from tavern.scripting.custom_tools import TEXT_EDITS

if TYPE_CHECKING:
    from tavern.core.models import Settings

DIRECT_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}

# Match model IDs and their dated snapshots, never a proxy's deployment alias.
# https://developers.openai.com/api/docs/guides/function-calling#custom-tools
TEXT_TOOL_MODELS = {
    "gpt-5",
    "gpt-5-mini",
    "gpt-5-nano",
    "gpt-5.1",
    "gpt-5.2",
    "gpt-5.3-codex",
    "gpt-5.4",
    "gpt-5.4-mini",
    "gpt-5.4-nano",
    "gpt-5.5",
    "gpt-5.6",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-6-astra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6.2-sol",
    "gpt-6.3-astra",
}


def _direct_text_model(settings: "Settings") -> str:
    direct = settings.auth_mode == "chatgpt_subscription" or (
        settings.auth_mode == "openai_api_key" and settings.base_url.rstrip("/") == API_ROOT
    )
    if (
        not direct
        or not settings.openai_text_tools
        or settings.api_mode != "responses"
        or settings.kemini.enabled
    ):
        return ""
    return re.sub(r"-\d{4}-\d{2}-\d{2}$", "", settings.model)


def native_tool_names(settings: "Settings") -> set[str]:
    """Transport capabilities only. The role's catalog still controls permissions."""
    model = _direct_text_model(settings)
    if model not in TEXT_TOOL_MODELS:
        return set()
    if settings._adapter_lane == "card_author":
        # Only the editor has single-content handoffs. Story handoffs include
        # structured chapter operations and must retain their function schema.
        names = {"write_handoff", "new_context"}
        if model == "gpt-6.3-astra":
            names.update(TEXT_EDITS)
        return names
    if settings._adapter_lane not in ("story", "advisor"):
        return set()
    # An advisor may inherit the story prefix, never its write permissions.
    names = {"write_plot"} if settings._story_plot_enabled is not False else set()
    if model == "gpt-6.3-astra":
        names.update(("write_story", "roll_dice"))
    return names


def model_details(item):
    result = {"id": item["slug"], "display_name": item.get("display_name") or item["slug"]}
    levels = item.get("supported_reasoning_levels")
    if isinstance(levels, list):
        supported, unavailable, seen = [], [], set()
        for level in levels:
            if (
                not isinstance(level, dict)
                or not isinstance(level.get("effort"), str)
                or level["effort"] in seen
            ):
                continue
            effort = level["effort"]
            seen.add(effort)
            if effort in DIRECT_EFFORTS:
                supported.append({"effort": effort, "description": str(level.get("description", ""))})
            else:
                unavailable.append({"effort": effort, "reason": "SIWC 接口不支持此档位"})
        result["supported_reasoning_levels"] = supported
        result["unavailable_reasoning_levels"] = unavailable
        if item.get("default_reasoning_level") in {level["effort"] for level in supported}:
            result["default_reasoning_level"] = item["default_reasoning_level"]
    return result
