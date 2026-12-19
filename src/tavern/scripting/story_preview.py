"""Provisional plain text for one open story segment."""

from tavern.core.kemini import KeminiConfig
from tavern.scripting.kemini import AuxiliaryParser


class StoryPreview:
    def __init__(self, kemini: KeminiConfig, *, direct: bool = False, namespace: str | None = None) -> None:
        self.auxiliary = AuxiliaryParser(kemini) if kemini.enabled else None
        self.final_items: set[int] = set()
        self.direct = direct
        self.namespace = namespace
        self.story_index: int | None = None

    def feed(self, event: dict, text: str, api: str) -> str:
        if self.direct:
            # ResponsesOutput has checked the item ID and index. Only preview
            # the first addressed story call, never other arguments or notes.
            if event.get("type") == "response.output_item.added" and self.story_index is None:
                item = event["item"]
                if (
                    item.get("type") == "custom_tool_call"
                    and item.get("name") == "write_story"
                    and item.get("namespace") == self.namespace
                ):
                    self.story_index = event["output_index"]
            if (
                event.get("type") == "response.custom_tool_call_input.delta"
                and self.story_index is not None
                and event.get("output_index") == self.story_index
            ):
                return event["delta"]
            return ""
        if api == "responses":
            # Only a positively identified final message is safe to stream.
            # Unphased providers still deliver the authoritative text at EOF.
            if event.get("type") == "response.output_item.added":
                item = event["item"]
                if item.get("type") == "message" and item.get("phase") == "final_answer":
                    self.final_items.add(event["output_index"])
            if event.get("output_index") not in self.final_items:
                return ""
        if self.auxiliary is not None and text:
            return self.auxiliary.feed(text)
        return text
