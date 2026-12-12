"""Choose the source of a worldbook query before ranking, without editing the history."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from tavern.conversation.context import matches
from tavern.search.retrieval_config import RetrievalSettings


def continues(text: str) -> bool:
    return text.strip().lower() in ("", "继续", "继续剧情", "continue", "続けて")


def query_input(story: str, ooc: str) -> str:
    return "\n".join(filter(None, [story, ooc]))


def normalized(text: str) -> str:
    return "".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()))


# A missing pronoun does not establish a change of subject. In particular, short
# questions can omit the subject completely. Require a transition or a new authored key.
_REFERENCE = re.compile(
    r"(?<!其)他|她|它|前者|后者|两者|两人|二人|双方|对方|另一[位人个]|[这那][个人位件里些种对座条本家份名场段两]"
    r"|刚才|之前|刚刚|刚说|上面|上述|当时|后来|此[人物处事刻]|接着|那又|刚提|那里|眼前|其中|该[地人名组织]"
)
_BACK = re.compile(
    r"^(?:我[又再]?问|再问|那|可是|可|但|所以|不过|至于|还有|结果|如果|要是|当时|为什么|请问|听说|说到|跟着|对了|我想问|我想知道|[，。 ])*"
    r"(?:你|我俩|他|她|它|这|那[一个人位件里些种对座条本家份名场段两]|前者|后者|此|其中|两人|双方|对方|后来)"
)
_CHANGE = re.compile(
    r"换(?:个|一个|到|下|一)?(?:话题|问题|件事|场景|地方|目标|人)|另[问说聊]一?件"
    r"|(?:不|别|无需|不要)(?:再|继续|用)?(?:管|谈|看|问|聊|追|查|提|理|找|说|考虑)"
    r"|搁置|跳过|丢开|算了|作罢|暂缓|到此为止|告一段落|转[去而场]|改[查问去看]|话锋一转|话题一转|题外话"
)
_PUT_ASIDE = re.compile(r"放下|搁下|撇开|转向|放一边")
_PRIOR = re.compile(
    r"上[回轮面次个]|前[一个面头]|之前|刚才|旧[事话线]|原[先来]|手头|先前|那[个件条茬]|话题|问题|这[个件条茬]"
)
_KEEP = re.compile(
    r"继续|照旧|仍[需得要然]|还[是得要]|也[要查]|一[起并]|别[忘停漏]|不[要用]?[忘停漏]|保留|两[件边]|同时|照[办常]|依旧|接着|别落下|照查|都[得要查]"
    r"|(?:计划|安排|委托|任务)(?:还在|不变|照常)"
)
_MORE = re.compile(
    r"另外|另[有想问查]|还[要得想请需]|同时|顺便|再[去查看找问]|外加|也[要得想请需]|一并|还有|两[边件项]|都[得要查]"
)
_COMMON = frozenset(
    "怎么 什么 多少 一下 那个 这个 一个 哪个 现在 后来 个人 资料 介绍 记录 人物 条目 档案 我想 想看 想查 谁是 有没有 可以 时候 具体".split()
)

Route = Literal["plain", "follow", "current", "both"]


def _route(clue: str, text: str, entries: list[dict]) -> Route:
    from tavern.search.retrieval import grams

    first = text[:35]
    refers_back = _BACK.match(first)
    if not refers_back and (_CHANGE.search(first) or (_PUT_ASIDE.search(first) and _PRIOR.search(first))):
        return "current"
    if (keep := _KEEP.search(first)) and _MORE.search(text, keep.end()):
        return "both"
    if (
        refers_back
        or len(normalized(text)) < 11
        or _REFERENCE.search(text)
        or (set(grams(clue)) & set(grams(text))) - _COMMON
    ):
        return "follow"
    for entry in entries:
        if entry.get("use_regex"):
            continue
        for key in entry["keys"]:
            if len(key) < 2 or key.startswith("/") or key.isnumeric():
                continue
            if matches(key, text, entry) and not matches(key, clue, entry):
                return "current"
    return "follow"


@dataclass(frozen=True, slots=True)
class QueryPlan:
    route: Route
    primary: str
    sources: tuple[str, ...] = ()
    prior: str = ""

    @property
    def query(self) -> str:
        # Author conditions and recursion see both subjects when the user asks for both.
        return query_input(self.prior, self.primary)


def plan_query(
    history: list[dict],
    user_input: str,
    config: RetrievalSettings,
    story: str | None,
    entries: list[dict],
    *,
    rerank: bool,
) -> QueryPlan:
    """Only story text, without OOC, determines whether a continuation needs the last message."""
    story = user_input if story is None else story
    current = user_input.strip()
    clues = (
        [m for m in history if m.get("retrieval_query")][-config.query_lookback :]
        if config.query_lookback
        else []
    )
    if not clues:
        if continues(story) and history:
            from tavern.search.retrieval import tokenize

            previous = history[-1].get("model", history[-1].get("raw", ""))
            fallback = " ".join(dict.fromkeys(tokenize(previous)))
            return QueryPlan("follow", query_input(fallback, current))
        return QueryPlan("plain", current)
    prior = "\n".join(m["retrieval_query"] for m in clues)
    route = "follow" if continues(story) else _route(prior, current, entries)
    if route == "current":
        return QueryPlan(route, current)
    sources = tuple(m["id"] for m in clues)
    if route == "both" and rerank:
        return QueryPlan(route, current, sources, prior)
    return QueryPlan("follow", query_input(prior, current).strip(), sources)


def query_text(history, user_input, config, story=None):
    """Plain assembly for callers without a worldbook or a separate ranking pass."""
    return plan_query(history, user_input, config, story, [], rerank=False).query


_ASK = re.compile(
    r"谁|什么|哪|几|多[少高大长久远重]|怎|如何|为何|原因|能否|是否|有无|想[找查问知]|要[查找]|再[查找问]|查[查看清一下]|[吗呢么？?]"
)
_PAIR = re.compile(r"分别|前者|后者|[各两]自|各是|各叫|都要|一([个位人边面]).{2,80}一\1")
_BOUNDARY = re.compile(r"\n+|[。！？!?；;，,、]")
_REQUEST = re.compile(r"请|给我|帮我|列出|介绍|告诉我|资料|条目|档案|(?:^|再|想|要|也|还|另|顺便)[查找]")


def facets(text: str, hits: int) -> tuple[str, ...]:
    """Choose at most one boundary. Never split a large input repeatedly to test every prefix."""
    if hits >= 2 or not _BOUNDARY.search(text):
        return ()
    size = len(normalized(text))
    best = None
    pos = left = 0
    for m in _BOUNDARY.finditer(text):
        left += len(normalized(text[pos : m.start()]))
        pos = m.end()
        if min(left, size - left) < 4:
            continue
        tier = 0 if m[0].startswith("\n") else 2 if m[0] in "，,、" else 1
        choice = (tier, abs(size - 2 * left), pos)
        if best is None or choice < best:
            best = choice
    if best is None:
        return ()
    tier, _, pos = best
    a, b = text[:pos].strip(), text[pos:].strip()
    if tier == 2:
        a = a[:-1]
    if normalized(a) == normalized(b):
        return ()
    first = _ASK.search(a) or _REQUEST.search(a)
    second = _ASK.search(b) or _REQUEST.search(b)
    if hits == 0:
        # A comma or a dangling reference is insufficient to turn a valid empty
        # answer into two searches. Each side must be a separate request.
        if tier == 2 or not (first and second):
            return ()
        if any(_BACK.match(s[:35]) or _REFERENCE.search(s) for s in (a, b)):
            return ()
    elif not ((first or second) and _PAIR.search(text)):
        # A narrative pair of actions ("一边…一边…") alone needs no extra pass.
        # Avoid asking the second half about a pronoun stripped of its subject.
        if not (second and (first or _MORE.match(b))) or _BACK.match(b[:35]) or _REFERENCE.search(b):
            return ()
    return a, b
