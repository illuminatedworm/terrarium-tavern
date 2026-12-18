"""Story-only response transport; never dispatches or repairs business tools."""

from tavern.core.kemini import KeminiConfig


class AuxiliaryParser:
    def __init__(self, config: KeminiConfig):
        self.tags = {
            tag: kind
            for enabled, tag, kind in (
                (config.enabled, "thinking", "thinking"),
                (config.enabled and config.normal_disclaimer_enabled, "disclaimer", "disclaimer"),
            )
            if enabled
        }
        self.wrappers = ("<Interleaving>", "</Interleaving>") if config.enabled else ()
        self.buffer, self.hidden, self.current = "", "", ""
        self.fence = ""
        self.parts = []

    def feed(self, text: str, *, final: bool = False) -> str:
        self.buffer += text
        output = []
        while self.buffer:
            markers = (
                [f"</{self.hidden}>"]
                if self.hidden
                else [self.fence]
                if self.fence
                else [*[f"<{tag}>" for tag in self.tags], *self.wrappers, "```", "~~~"]
            )
            matches = [(self.buffer.find(marker), marker) for marker in markers if marker in self.buffer]
            if matches:
                index, marker = min(matches)
                before, self.buffer = self.buffer[:index], self.buffer[index + len(marker) :]
                if marker in ("```", "~~~"):
                    output.append(before + marker)
                    self.fence = "" if self.fence else marker
                    continue
                if marker in self.wrappers:
                    output.append(before)
                    continue
                if self.hidden:
                    self.parts.append({"kind": self.tags[self.hidden], "text": self.current + before})
                    self.hidden, self.current = "", ""
                else:
                    output.append(before)
                    self.hidden = marker[1:-1]
                continue
            hold = (
                max(
                    (
                        n
                        for marker in markers
                        for n in range(1, len(marker))
                        if self.buffer.endswith(marker[:n])
                    ),
                    default=0,
                )
                if not final
                else 0
            )
            ready = self.buffer[:-hold] if hold else self.buffer
            self.buffer = self.buffer[-hold:] if hold else ""
            if self.hidden:
                self.current += ready
            else:
                output.append(ready)
            break
        if final and self.hidden:
            raise ValueError(f"实验输出的 <{self.hidden}> 未闭合，本回合未提交；原始回复保留在工作记录中")
        return "".join(output)


def split_auxiliary(text: str, config: KeminiConfig) -> tuple[str, list[dict], ValueError | None]:
    if not text or not config.enabled:
        return text, [], None
    parser = AuxiliaryParser(config)
    visible = parser.feed(text)
    try:
        visible += parser.feed("", final=True)
    except ValueError as error:
        # The response is rejected, but its visible prefix can still be replayed as commentary.
        return visible, parser.parts, error
    return visible, parser.parts, None
