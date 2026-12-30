"""Explicitly requested persona tools, staged until the authoring turn commits."""

import copy

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tavern.core.async_io import run_io
from tavern.core.models import PersonaEdit

PERSONA_SCOPE = {
    "off": "不得访问用户角色库，仍可读取已引用的快照。",
    "read": "用户角色库只可查阅。",
    "create": "用户角色库仅可新增，可查阅和修改本任务新建的角色。",
    "update": "用户角色库仅可查阅和修改已有角色。",
    "write": "用户角色库可查阅、新增和修改。",
}


def permits_change(access: str, change: dict) -> bool:
    return access == "write" or access == ("create" if change["base_version"] == 0 else "update")


def persona_tools(access: str) -> set[str]:
    names = {"read_persona_reference"}
    if access in {"read", "update", "write"}:
        names.add("list_personas")
    if access in {"read", "create", "update", "write"}:
        names.add("read_persona")
    if access in {"create", "write"}:
        names.add("create_persona")
    if access in {"create", "update", "write"}:
        names.add("update_persona")
    return names


def apply_persona_scope(owner, *, steering: bool) -> None:
    """A supplement has its own grant. The composer lists changes it will discard."""
    if not steering:
        return
    access = owner.request.get("persona_access", "off")
    owner.persona_reads = {}
    for ref, change in list(owner.persona_changes.items()):
        if not permits_change(access, change):
            del owner.persona_changes[ref]
        else:
            change["request_ref"] = owner.current_refs[-1]


class PersonaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_ref: str = Field(
        pattern=r"^H[1-9]\d*$",
        description="明确要求此操作的最新用户消息 H 编号。引用资料、讨论玩家身份不授权操作。",
    )


class PersonaList(PersonaRequest):
    query: str = Field(
        default="",
        max_length=1000,
        description="可选的名称子串，默认列出全部名称。",
    )


class PersonaRead(PersonaRequest):
    persona_ref: str = Field(
        pattern=r"^P[1-9]\d*$",
        description="本制卡对话的 P 编号。",
    )


class PersonaReferenceRead(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    persona_ref: str = Field(
        pattern=r"^P[1-9]\d*$",
        description="当前已引用快照的 P 编号。",
    )


class PersonaCreate(PersonaRequest):
    name: str = Field(
        min_length=1,
        max_length=100,
        description="名称，1–100 字符，不能全为空白。",
    )
    description: str = Field(
        default="",
        description="完整介绍，默认空文本。",
    )


class PersonaUpdate(PersonaRead):
    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="新名称，省略保留。",
    )
    description: str | None = Field(
        default=None,
        description="新介绍，省略保留，空串清空。",
    )
    revert: bool = Field(
        default=False,
        description="仅撤销本任务尚未保存的修改，不同时填写其他变更。",
    )

    @model_validator(mode="after")
    def fields(self):
        if self.revert and (self.name is not None or self.description is not None):
            raise ValueError("撤销待保存修改时不能同时填写名称或介绍")
        if not self.revert and self.name is None and self.description is None:
            raise ValueError("请提供要修改的名称或介绍")
        return self


PERSONA_SPECS = {
    "read_persona_reference": (
        PersonaReferenceRead,
        "按需读取已引用用户角色的完整快照，不查询实时角色库。",
    ),
    "list_personas": (
        PersonaList,
        "按用户要求查角色库名称和 P 编号，不读介绍。",
    ),
    "read_persona": (
        PersonaRead,
        "读最新名称和介绍，冲突时一并返回待合并修改。仅新增权限只可读本任务新角色。",
    ),
    "create_persona": (
        PersonaCreate,
        "仅按明确要求新增用户角色，任务成功后直接入库。",
    ),
    "update_persona": (
        PersonaUpdate,
        "先用 read_persona 读取当前版本，再改指定字段。任务成功时入库。仅新增权限只可改本任务新角色。",
    ),
}


class PersonaTools:
    def require_persona_request(self, ref):
        message = self.source_message(ref, "user")
        if not self.owner.current_refs or ref != self.owner.current_refs[-1]:
            raise ValueError("用户角色操作必须依据本轮最新用户请求，不能沿用旧回合或已被补充要求替代的授权")
        return message

    def persona_refs(self):
        return self.owner.working["state"].setdefault("persona_refs", {})

    def persona_record(self, ref):
        refs = self.persona_refs()
        if ref not in refs:
            raise ValueError("用户角色引用不存在；请先按用户要求调用 list_personas")
        change = self.owner.persona_changes.get(ref)
        if refs[ref] is None:
            if not change:
                raise ValueError("此用户角色的未保存创建已撤销")
            return {"id": None, "version": 0, **change["data"]}, False
        current = self.owner.store.persona(refs[ref])
        conflict = bool(change and change["base_version"] != current["version"])
        if change and not conflict:
            current.update(change["data"])
        return current, conflict

    @staticmethod
    def persona_content(record):
        return {key: record[key] for key in ("name", "description")}

    async def read_persona_reference(self, args):
        snapshot = self.owner.working["state"].get("persona_attachments", {}).get(args.persona_ref)
        if snapshot is None:
            raise ValueError("该用户角色未在本对话中引用，或引用已移除")
        return {"persona_ref": args.persona_ref, **self.persona_content(snapshot)}

    async def list_personas(self, args):
        await run_io(self.require_persona_request, args.request_ref)
        query = self.view.restore(args.query).casefold()
        # A listing only needs names and versions. Keep the order of the
        # snapshot and reserve new handles together, even for a large library.
        library = await run_io(self.owner.edits.persona_headers)
        matches = [pid for pid, row in library.items() if query in row["name"].casefold()]
        if not matches and not self.owner.persona_changes:
            return {"personas": []}
        refs = self.persona_refs()
        by_id = {pid: ref for ref, pid in refs.items() if pid is not None}
        missing = [pid for pid in matches if pid not in by_id]
        reserved = (
            await run_io(self.owner.edits.reserve_refs, self.owner.wid, len(missing), "P") if missing else []
        )
        for ref, pid in zip(reserved, missing, strict=True):
            by_id[pid], refs[ref] = ref, pid
        rows = {}
        for pid in matches:
            ref = by_id[pid]
            rows[ref] = {"persona_ref": ref, "name": library[pid]["name"]}
        for ref, change in self.owner.persona_changes.items():
            current = library.get(refs[ref])
            name = change["data"]["name"]
            status = {"pending": True}
            if current and current["version"] != change["base_version"]:
                status["pending_conflict"] = True
                name = current["name"]
            elif current is None and refs[ref] is not None:
                status["deleted_from_library"] = True
            if query in name.casefold():
                rows[ref] = {"persona_ref": ref, "name": name, **status}
            else:
                rows.pop(ref, None)
        return {"personas": list(rows.values())}

    async def read_persona(self, args):
        await run_io(self.require_persona_request, args.request_ref)
        if (
            self.owner.request["persona_access"] == "create"
            and self.persona_refs().get(args.persona_ref) is not None
        ):
            raise ValueError("仅新增权限只能查看本任务新建的用户角色")
        record, conflict = await run_io(self.persona_record, args.persona_ref)
        self.owner.persona_reads[args.persona_ref] = copy.deepcopy(record)
        result = {"persona_ref": args.persona_ref, **self.persona_content(record)}
        if conflict:
            result.update(
                pending_conflict=True,
                pending_edit=self.owner.persona_changes[args.persona_ref]["data"],
                notice="已返回最新保存版本；旧待保存修改尚未合并，请按用户要求合并后重新 update_persona，或撤销待保存修改。",
            )
        return result

    async def create_persona(self, args):
        await run_io(self.require_persona_request, args.request_ref)
        edit = PersonaEdit(name=self.view.restore(args.name), description=self.view.restore(args.description))
        if not edit.name.strip():
            raise ValueError("用户角色名称不能为空白")
        ref = await run_io(self.owner.edits.reserve_ref, self.owner.wid, prefix="P")
        self.persona_refs()[ref] = None
        data = {"name": edit.name, "description": edit.description}
        self.owner.persona_changes[ref] = {"data": data, "base_version": 0, "request_ref": args.request_ref}
        self.owner.persona_reads[ref] = {"id": None, "version": 0, **data}
        return {"persona_ref": ref, **data, "saved_to_library": False, "pending": True}

    async def update_persona(self, args):
        await run_io(self.require_persona_request, args.request_ref)
        if args.persona_ref not in self.persona_refs():
            raise ValueError("用户角色引用不存在")
        if (
            self.owner.request["persona_access"] == "create"
            and self.persona_refs()[args.persona_ref] is not None
        ):
            raise ValueError("仅新增权限不能修改已有用户角色")
        if args.revert:
            removed = self.owner.persona_changes.pop(args.persona_ref, None)
            self.owner.persona_reads.pop(args.persona_ref, None)
            return {
                "persona_ref": args.persona_ref,
                "discarded_pending": removed is not None,
                "notice": "已保存的用户角色未改变。",
            }
        record, _ = await run_io(self.persona_record, args.persona_ref)
        if self.owner.persona_reads.get(args.persona_ref) != record:
            raise ValueError("修改前请先用 read_persona 完整读取当前版本；用户角色可能已被其他编辑修改")
        data = self.persona_content(record)
        for field in ("name", "description"):
            if getattr(args, field) is not None:
                data[field] = self.view.restore(getattr(args, field))
        edit = PersonaEdit(**data)
        if not edit.name.strip():
            raise ValueError("用户角色名称不能为空白")
        self.owner.persona_changes[args.persona_ref] = {
            "data": data,
            "base_version": record["version"],
            "request_ref": args.request_ref,
        }
        self.owner.persona_reads[args.persona_ref] = {**record, **data}
        return {"persona_ref": args.persona_ref, **data, "saved_to_library": False, "pending": True}

    def commit_personas(self, db):
        for ref, change in self.owner.persona_changes.items():
            if (
                not permits_change(self.owner.request.get("persona_access", "off"), change)
                or change["request_ref"] != self.owner.current_refs[-1]
            ):
                raise ValueError("待存用户角色缺少本轮授权。请补充要求并选择本轮用户角色库权限。")
            edit = PersonaEdit(**change["data"], expected_version=change["base_version"])
            saved = self.owner.store.save_persona(self.persona_refs()[ref], edit, db=db)
            self.persona_refs()[ref] = saved["id"]
