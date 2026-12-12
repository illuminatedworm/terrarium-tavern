"""Scoped, revision-checked writes and short-lived, secret-preserving page undo."""

import time
import uuid
from copy import deepcopy
from functools import wraps
from threading import Lock
from uuid import UUID

from fastapi import Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError

from tavern.application.settings_view import (
    Scope,
    get_path,
    page_catalog,
    public_settings,
    settings_since,
    settings_view,
)
from tavern.core.channels import profile_key
from tavern.core.errors import NotFound
from tavern.core.json_values import same_json
from tavern.core.models import PreferencePreset
from tavern.core.settings import SettingsDocument
from tavern.search.retrieval_config import ModelProfile
from tavern.storage.store import Conflict


def put_path(value, path, replacement):
    parts = path.split(".")
    for part in parts[:-1]:
        value = value[int(part)] if isinstance(value, list) else value[part]
    if not isinstance(value, list) and parts[-1] not in value:
        raise ValueError("未知设置字段")
    value[int(parts[-1]) if isinstance(value, list) else parts[-1]] = deepcopy(replacement)


def editable(value):
    if isinstance(value, dict):
        return {
            key: editable(item) for key, item in value.items() if key not in {"capability", "capability_key"}
        }
    if isinstance(value, list):
        return [editable(item) for item in value]
    return value


class SettingsRead(BaseModel):
    known_revisions: dict[Scope, int] | None = None


class SettingsPatch(SettingsRead):
    expected_revision: int = Field(ge=0)
    changes: dict
    edit_session: str | None = None


class UndoRequest(SettingsRead):
    page: str
    expected_revision: int = Field(ge=0)


class PresetAppend(SettingsRead):
    preset: PreferencePreset


def remember_edits(editor, scope, paths, document):
    latest = editor["latest"][scope]
    fields = {path.split(".", 1)[0] for path in paths}
    saved = getattr(document, scope).model_dump(include=fields)
    for path in paths:
        root, dot, _ = path.partition(".")
        if not dot:
            latest[root] = saved[root]
        else:
            if root not in latest:
                # Start with this editor's baseline, not another window's changes
                # to sibling paths. Undo must still detect those conflicts.
                latest[root] = deepcopy(editor["baseline"][scope][root])
            try:
                put_path(latest, path, get_path(saved, path))
            except (IndexError, KeyError, TypeError, ValueError):
                # Another window can create a nullable profile or a list slot absent
                # from our baseline. Keep that ancestor divergent for the undo check.
                continue


def validate_document(raw):
    try:
        return SettingsDocument.model_validate(raw)
    except ValidationError as error:
        # Pydantic's default exception text includes rejected values, including secrets.
        raise ValueError(
            "；".join(
                f"{'.'.join(map(str, e['loc']))}：{e['msg']}" for e in error.errors(include_input=False)
            )
        ) from None


def same_probe_config(before: ModelProfile, after: ModelProfile) -> bool:
    return all(
        getattr(before, key) == getattr(after, key)
        for key, field in ModelProfile.model_fields.items()
        if not field.exclude and key not in {"capability", "capability_key"}
    )


def probe_target(profile: ModelProfile | None, providers) -> tuple | None:
    """The connection that a saved capability result describes."""
    if profile is None or not profile.provider_id:
        return None
    provider = next(p for p in providers if p.id == profile.provider_id)
    return (
        profile.provider_id,
        profile.model,
        profile.api_mode,
        profile.api_path,
        provider.base_url,
        provider.api_key,
        provider.auth_mode,
        provider.chatgpt_account_id,
    )


def invalidate_capabilities(old, new):
    def changed(before, after):
        return probe_target(before, old.shared.providers) != probe_target(after, new.shared.providers)

    for previous, updated in (
        (old.story.novel_research, new.story.novel_research),
        (old.shared.advisor, new.shared.advisor),
    ):
        for key in ("model", "official_model"):
            before, after = getattr(previous, key), getattr(updated, key)
            if after is not None and (
                before is None or changed(before, after) or not same_probe_config(before, after)
            ):
                after.capability, after.capability_key = "unknown", ""
    for scope, key, after in new.profiles():
        before = getattr(getattr(old, scope), key)
        if not after.provider_id or changed(before, after):
            after.capability, after.capability_key = "unknown", ""


def merge_providers(providers, previous):
    """Apply the same connection and secret rules to list and dotted field edits."""
    if not isinstance(providers, list) or not all(
        isinstance(item, dict) and isinstance(item.get("id"), str) for item in providers
    ):
        raise ValueError("提供商设置须为含有标识的对象列表")
    existing = {item.id: item for item in previous}
    for item in providers:
        item.pop("has_api_key", None)
        item.pop("uses_env_api_key", None)
        old = existing.get(item["id"])
        if old is None:
            continue
        if item.get("auth_mode", "api_key") != old.auth_mode:
            raise ValueError("提供商的连接方式创建后不可修改，请新建连接")
        if item.get("api_key", "") == "":
            item["api_key"] = old.api_key


def save_changes(store, db, old: SettingsDocument, raw: dict) -> SettingsDocument:
    new = validate_document(raw)
    invalidate_capabilities(old, new)
    for scope in new.revisions:
        if getattr(new, scope) != getattr(old, scope):
            new.revisions[scope] += 1
    if new.revisions != old.revisions:
        store.write_settings(db, old, new)
    return new


def register_settings_routes(app, store):
    snapshots = {}
    pages = {page["id"]: page for page in page_catalog()}
    editor_lock = Lock()

    def serialized_edit(action):
        # SQLite writes and undo baselines used to be serialized by blocking
        # the SSE loop. Preserve their order even when two windows save at once.
        @wraps(action)
        def run(*args, **kwargs):
            with editor_lock:
                return action(*args, **kwargs)

        return run

    def prune():
        for key in list(snapshots):
            if snapshots[key]["expires"] < time.monotonic():
                del snapshots[key]

    def snapshot(token):
        prune()
        if token not in snapshots:
            raise Conflict("设置编辑已过期，请关闭并重新打开设置")
        snapshots[token]["expires"] = time.monotonic() + 7200
        return snapshots[token]

    @app.get("/api/debug/failed-requests")
    def failed_requests(offset: int = Query(default=0, ge=0)):
        from tavern.storage.request_debug import BODY_LIMIT, MAX_RECORDS, RequestDebugLog

        log = RequestDebugLog(store.root, store.settings_document().shared)
        items, total = log.page(offset)
        return {
            "items": items,
            "total": total,
            "body_limit_bytes": BODY_LIMIT,
            "display_limit": MAX_RECORDS,
        }

    @app.delete("/api/debug/failed-requests")
    def clear_failed_requests():
        from tavern.storage.maintenance import clear_request_debug

        return clear_request_debug(store)

    @app.get("/api/debug/failed-requests/{identity}")
    def download_failed_request(identity: UUID):
        from tavern.storage.request_debug import RequestDebugLog

        path = RequestDebugLog(store.root, store.settings_document().shared).path(identity.hex)
        if not path.is_file():
            raise NotFound("失败请求记录不存在或已清理")
        return FileResponse(
            path,
            media_type="application/zip",
            filename=f"failed-request-{identity.hex}.zip",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/settings")
    def read_settings(story_revision: int | None = None, shared_revision: int | None = None):
        if story_revision is not None and shared_revision is not None:
            with store.connection() as db:
                return settings_since(db, story_revision, shared_revision)
        return public_settings(store.settings_document())

    @app.post("/api/settings/edit-sessions")
    @serialized_edit
    def open_editor(payload: SettingsRead | None = None):
        prune()
        if len(snapshots) >= 64:
            raise Conflict("设置编辑窗口过多，请先关闭其他窗口")
        doc = store.settings_document()
        token = uuid.uuid4().hex
        snapshots[token] = {
            "baseline": doc.model_dump(),
            "latest": {"story": {}, "shared": {}},
            "expires": time.monotonic() + 7200,
        }
        return {"id": token, "settings": settings_view(doc, payload.known_revisions if payload else None)}

    @app.delete("/api/settings/edit-sessions/{token}")
    @serialized_edit
    def close_editor(token: str):
        snapshots.pop(token, None)
        return {"ok": True}

    @app.post("/api/settings/preference-presets")
    def append_preset(payload: PresetAppend):
        # Deduplicate and append to the current list under the same write lock.
        # Independent windows may hold older copies of the list.
        with store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = store.settings_document(db=db)
            content = payload.preset.content.strip()
            existing = next((p for p in old.shared.preference_presets if p.content.strip() == content), None)
            if existing is None:
                raw = old.model_dump()
                raw["shared"]["preference_presets"].append(payload.preset.model_dump())
                new = save_changes(store, db, old, raw)
            else:
                new = old
        preset = existing or payload.preset
        return {
            "id": preset.id,
            "name": preset.name,
            "created": existing is None,
            "settings": settings_view(new, payload.known_revisions, old),
        }

    @app.patch("/api/settings/{scope}")
    @serialized_edit
    def patch(scope: Scope, payload: SettingsPatch):
        editor = snapshot(payload.edit_session) if payload.edit_session else None
        with store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = store.settings_document(db=db)
            if old.revisions[scope] != payload.expected_revision:
                raise Conflict("设置已在其他窗口改变，请重新载入后再修改；当前草稿仍保留")
            raw = old.model_dump()
            for path, value in payload.changes.items():
                if scope == "shared" and path.startswith("web") and "has_api_key" in path.split("."):
                    raise ValueError("密钥状态只能由服务器更新")
                if any(part in {"capability", "capability_key"} for part in path.split(".")):
                    raise ValueError("模型能力只能通过连接检查更新")
                try:
                    original = get_path(raw[scope], path)
                except (IndexError, KeyError, TypeError, ValueError):
                    raise ValueError("未知设置字段") from None
                if (
                    scope == "shared"
                    and path.startswith("providers.")
                    and path.endswith(".id")
                    and value != original
                ):
                    raise ValueError("不能单独改写提供商标识，请新建连接")
                if scope == "shared" and isinstance(value, dict):
                    from tavern.web.config import merge_web_secrets

                    if path == "web":
                        value = merge_web_secrets(value, original)
                    elif path in {"web.exa", "web.tavily"}:
                        name = path.split(".")[1]
                        value = merge_web_secrets({name: value}, {name: original})[name]
                if isinstance(value, dict):
                    # Parent profile writes cannot forge server-owned capability fields either.
                    def protect(v, o):
                        if not isinstance(o, dict):
                            o = {}
                        for k, child in v.items():
                            if k in {"capability", "capability_key"} and child != o.get(
                                k, "unknown" if k == "capability" else ""
                            ):
                                raise ValueError("模型能力只能通过连接检查更新")
                            if isinstance(child, dict):
                                protect(child, o.get(k, {}))

                    protect(value, original)
                put_path(raw[scope], path, value)
            if scope == "shared" and any(path.split(".", 1)[0] == "providers" for path in payload.changes):
                merge_providers(raw[scope]["providers"], old.shared.providers)
            new = save_changes(store, db, old, raw)
        if editor:
            remember_edits(editor, scope, payload.changes, new)
        return settings_view(new, payload.known_revisions, old)

    @app.post("/api/settings/edit-sessions/{token}/undo")
    @serialized_edit
    def undo(token: str, payload: UndoRequest):
        editor = snapshot(token)
        if payload.page not in pages:
            raise ValueError("未知设置页")
        page = pages[payload.page]
        scope = page["scope"]
        with store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            old = store.settings_document(db=db)
            if old.revisions[scope] != payload.expected_revision:
                raise Conflict("设置已在其他窗口改变，未执行撤回")
            raw = old.model_dump()
            latest = editor["baseline"][scope] | editor["latest"][scope]
            for path in page["paths"]:
                baseline = editor["baseline"][scope]
                if path == "official_model.message_adapter":
                    # The model page owns creating/removing the profile. Undo
                    # on the investigation page must only restore the mapping.
                    if (raw[scope]["official_model"] is None) != (latest["official_model"] is None):
                        raise Conflict("官方渠道配置已改变，未执行撤回")
                    if raw[scope]["official_model"] is None:
                        continue
                    if baseline["official_model"] is None:
                        # blankChannelProfile copies the standard profile on creation.
                        baseline = {**baseline, "official_model": baseline["model"]}
                current = get_path(raw[scope], path)
                expected = get_path(latest, path)
                if not same_json(current, expected) and not same_json(editable(current), editable(expected)):
                    raise Conflict("本页设置已被其他操作修改，未执行撤回")
                replacement = get_path(baseline, path)
                if current is not None and isinstance(replacement, dict) and "capability" in replacement:
                    replacement = {
                        **replacement,
                        "capability": current["capability"],
                        "capability_key": current["capability_key"],
                    }
                put_path(raw[scope], path, replacement)
            new = save_changes(store, db, old, raw)
        remember_edits(editor, scope, page["paths"], new)
        return settings_view(new, payload.known_revisions, old)


def save_probe(store, role, result, captured):
    scope = "shared" if role in ("card_author", "advisor") else "story"
    channel = captured._settings_channel
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        doc = store.settings_document(db=db)
        owner = getattr(doc, scope)
        if role in ("advisor", "novel_research"):
            owner = getattr(owner, role)
            key = "official_model" if channel == "chatgpt" else "model"
        else:
            key = profile_key(role, channel)
        profile, before = getattr(owner, key), getattr(captured, role)
        if (
            profile is None
            or probe_target(profile, doc.shared.providers) != probe_target(before, captured.providers)
            or (role in ("advisor", "novel_research") and not same_probe_config(before, profile))
        ):
            raise Conflict("检查期间模型连接已改变，请重新检查")
        # A SettingsDocument alone has no active login. Verify the same live
        # grant used for the request, including a logout or reauthorization.
        if result.auth_mode == "chatgpt_subscription":
            store.chatgpt.require_account(result.chatgpt_account_id, result._auth_generation)
        profile.capability, profile.capability_key = result.capability, result.capability_key
        doc.revisions[scope] += 1
        db.execute("UPDATE meta SET value=? WHERE key='settings'", (doc.model_dump_json(),))
