"""Provisional plain text for one open story segment."""

from tavern.core.kemini import KeminiConfig
from tavern.scripting.kemini import AuxiliaryParser


class StoryPreview:
    def __init__(self, kemini: KeminiConfig) -> None:
        self.auxiliary = AuxiliaryParser(kemini) if kemini.enabled else None
        self.final_items: set[int] = set()

    def feed(self, event: dict, text: str, api: str) -> str:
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
