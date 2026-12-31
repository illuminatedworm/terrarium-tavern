"""Branch-local ending materials and the append-only epilogue protocol supplement."""

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MIN_ROUNDS = 10


class Work(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    history: str = ""
    chapters: list[str] = Field(default_factory=list)
    farewell: str = ""

    def complete(self) -> bool:
        return bool(self.history.strip() and self.chapters and all(c.strip() for c in self.chapters))


class Exchange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    player: str
    reply: str


class Ending(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    active: bool = False
    extended: bool = False
    wishes: str = Field(default="", max_length=16000)
    source: Literal["player", "discussion"] = "player"
    notes: str = ""
    invitation: Literal["none", "shown", "dismissed"] = "none"
    exchanges: list[Exchange] = Field(default_factory=list)
    # Earlier discussions stay readable after leaving but cannot silently
    # re-activate old expectations when the player re-enters on the same node.
    discussion_start: int = Field(default=0, ge=0)
    draft: Work | None = None
    question: bool = False

    @model_validator(mode="after")
    def consistent(self) -> "Ending":
        if self.discussion_start > len(self.exchanges):
            raise ValueError("场外交流起点无效")
        if not self.active and (self.draft or self.question or self.notes or self.invitation != "none"):
            raise ValueError("已退出尾声，不能恢复旧的筹备或草稿")
        if self.question and not (self.exchanges and self.exchanges[-1].reply):
            raise ValueError("缺少待答复的场外问题")
        return self


class EndingEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0)
    extended: bool = False
    action: Literal["enter", "wishes", "dismiss", "return", "leave", "seal"]
    wishes: str = Field(default="", max_length=16000)


# Deliberately independent of config.tool_protocol, its fixed prefix and the tool catalog.
PATCH = """尾声专用工具协议补丁。仅在尾声生效，冲突处以本补丁最新要求为准。
玩家希望一起完成故事。约用5～10个游玩回合自然收束，无倒计时，可调整未展开的远期规划，尊重既有事实和玩家承诺。
创造重访、选择和告别的机会，角色不必知道故事将结束。回顾开场及早中晚各时期，用笔记、章节和历史检索定位，再回读关键原文，留意早已离场的人物与小事。
可在本轮最后一次普通文本回复中用以下标签，标签不得放进正文、工具参数或过程备注。
<筹备>更新后的完整工作笔记，区分事实、疑点和构思，记下已回顾的时期与历史线索</筹备>，逐轮完善。
<场外>给共同作者的直接回复</场外>，可主动询问重大选择，默认不剧透。只有玩家在场外明确更改期待时才用<约定>最新完整期待，最多16000字</约定>，否则沿用原值。
场外讨论和草稿均非已发生剧情。旧笔记与玩家最新明确意愿冲突时按玩家意愿修订，不能替玩家决定未授权的重大人生选择。
可以共同作者的身份谈人物与主题，除非玩家主动询问，别提前揭晓未来。"""
PLAY = """扮演或要求续写时按原协议交付正文，最后可同时给场外回复。适合停下时在最后回复加<邀请落幕/>，不要反复邀请。
重生成仍须交付正文。仅有场外发言且意在讨论的新输入，直接以<场外>回复</场外>结束，不写正文，不推进剧情，免除建纲和变量要求，不做剧情写入或媒体计划。"""
WRITE = """本次只撰写或修订结局，免除正文、建纲和变量要求。仅查阅和回顾，不开写剧情、不改世界、不发起调查或媒体任务。
充分核对各阶段后，直接用普通文本分篇交付，不调用正文工具。使用以下成对标签，标签内是可独立阅读的完整纯文本：
<历程>分阶段回顾已发生的事件、选择、关系与小事，几分钟可读完，不虚构</历程>
<篇章1>自拟标题及文学作品</篇章1>，可依次写篇章2、篇章3等。文学部分为主，按题材自由选择尾声、来信、纪念册、后日谈等，
回应人物命运与玩家的影响，自然呼应早期细节，允许留白。不强求圆满或悲剧，揭示真相须有依据。
<后记>写给玩家的简短告别，具体自然，不套用感谢模板</后记>
可以分多次回复，每次交付完整的一个或多个部分。还需继续时末尾加<继续撰写/>，全部完成加<交稿/>。
局部修订只发改动部分的完整替换稿，沿用原篇章编号，其余保留。确需玩家决定时单独用<场外>问题</场外>暂停等待答复。
交稿后，玩家也可只交流或道别，此时只用<场外>回复</场外>，无需改稿。"""


def supplement(ending: dict, writing: bool) -> str:
    if not ending.get("active"):
        return (
            "尾声已撤销。此前的尾声补丁、期待和筹备内容全部失效，恢复原剧情工具协议，纯场外发言也照常续写。"
        )
    data = {
        "当前期待": ending["wishes"],
        "筹备笔记": ending["notes"],
        "本节点场外交流": ending["exchanges"][ending.get("discussion_start", 0) :],
        "已邀请": ending["invitation"] != "none",
    }
    if writing:
        data["等待答复后继续撰写"] = ending["question"]
        data["已保存稿件（history 为历程，chapters 从第1篇开始，farewell 为后记）"] = ending["draft"]
    return "\n".join(
        (PATCH, WRITE if writing else PLAY, "以下为创作资料：", json.dumps(data, ensure_ascii=False))
    )


_BLOCK = re.compile(r"<(筹备|约定|场外|历程|后记|篇章[1-9][0-9]*)>(.*?)</\1>", re.S)
_FLAG = re.compile(r"<(邀请落幕|继续撰写|交稿)\s*/>")


def prepare_writing(original: dict, working: dict, progress: dict | None, *, player: str) -> bool:
    """Restore the working copy and determine if a plain reply can leave it in review."""
    reviewing = bool(original["draft"] and not original["question"])
    if not progress:
        return reviewing

    # Older checkpoints treated a button click as player speech. The verified
    # request owns that fact. Keep all written parts and the node's earlier exchanges.
    if not player and progress["user"]["ooc"]:
        if working["wishes"] != original["wishes"]:
            correction = "本次没有玩家场外发言，之前的<约定>无效。请沿用玩家已保存的期待：" + json.dumps(
                original["wishes"], ensure_ascii=False
            )
            progress["resume_reason"] = "\n".join(filter(None, (progress.get("resume_reason"), correction)))
        working.update(wishes=original["wishes"], source=original["source"])
        start = len(original["exchanges"])
        exchanges = working["exchanges"]
        exchanges[start:] = [dict(player="", reply=e["reply"]) for e in exchanges[start:] if e["reply"]]

    # A writing task continues past an accepted part only for <继续撰写/>.
    # The task trace survives window changes. A final answer awaiting local
    # commit must also be checked, since older checkpoints inferred delivery
    # from the presence of a history and chapter alone.
    replies = (row["message"] for row in reversed(progress["new_trace"]) if row["message"].get("_ending"))
    if progress.get("ending_only"):
        from tavern.story.delivery import plain_story_parts

        final = next(replies, None)
        if not final:
            raise ValueError("尾声进度缺少最终答复，无法确认是否交稿")
        _, text = plain_story_parts(final)
        if "交稿" in _FLAG.findall(_BLOCK.sub("", text)):
            return True
        working["question"] = not reviewing or next(replies, None) is not None
        return not working["question"]
    return reviewing and next(replies, None) is None


def receive(
    current: dict,
    text: str,
    *,
    writing: bool,
    story: bool,
    player: str,
    discussion: bool,
    reviewing: bool = False,
) -> tuple[dict, bool]:
    """Only an explicit final answer can publish a discussion or advance the manuscript."""
    fields = {}
    for match in _BLOCK.finditer(text):
        name, value = match[1], match[2].strip()
        if name in fields or not value:
            raise ValueError("尾声标签内容不能为空或重复，请按补丁重新交付")
        fields[name] = value
    rest = _BLOCK.sub("", text)
    flags = set(_FLAG.findall(rest))
    if re.search(r"</?(筹备|约定|场外|历程|后记|篇章|邀请落幕|继续撰写|交稿)", _FLAG.sub("", rest)):
        raise ValueError("尾声标签不完整，请重新交付完整部分")
    ending = Ending.model_validate(current)
    if story:
        # Exchanges belong to their assistant anchor. A new reply starts a fresh list.
        ending.exchanges = []
        ending.discussion_start = 0
    if "筹备" in fields:
        ending.notes = fields.pop("筹备")
    if "约定" in fields:
        wishes = fields.pop("约定")
        if not player or len(wishes) > 16000:
            raise ValueError("更新约定需要玩家的场外发言，完整期待最多 16000 字")
        ending.wishes, ending.source = wishes, "discussion"
    reply = fields.pop("场外", "")
    if reply or (player and not story and "交稿" in flags):
        ending.exchanges.append(Exchange(player="" if story else player, reply=reply))
    if not writing:
        if fields or flags - {"邀请落幕"}:
            raise ValueError("须由玩家选择「撰写结局」后才能交稿")
        if not story and not (discussion and reply):
            raise ValueError("游玩须交付正文，纯场外商议请用 <场外>回复</场外> 明确答复")
        if flags and ending.invitation == "none":
            ending.invitation = "shown"
        return ending.model_dump(), False

    if flags - {"继续撰写", "交稿"} or len(flags) > 1:
        raise ValueError("请只选择继续撰写或交稿")
    if not flags:
        if not reply or fields:
            raise ValueError("请以 <继续撰写/> 或 <交稿/> 结束稿件，需询问玩家时单独使用 <场外>问题</场外>")
        # A history and one chapter can be only the beginning of a longer work.
        ending.question = not reviewing
        return ending.model_dump(), False

    work = ending.draft or Work()
    if not fields:
        raise ValueError("请交付至少一个完整的稿件部分")
    for name, value in fields.items():
        if name == "历程":
            work.history = value
        elif name == "后记":
            work.farewell = value
        else:
            index = int(name[2:]) - 1
            if index > len(work.chapters):
                raise ValueError("篇章编号须从 1 起连续，局部修订请沿用原编号")
            work.chapters[index : index + 1] = [value]
    more = "继续撰写" in flags
    if not more and not work.complete():
        raise ValueError("交稿前须完成故事历程和至少一篇文学结局")
    ending.draft, ending.question = work, False
    return ending.model_dump(), more
