"""Release regressions use invented lore, never the private playthrough."""

import json
import sqlite3
import time

import pytest

from tavern.core.models import SessionCreate, Settings, TurnRequest
from tavern.storage.store import Store


def test_database_version_is_stable_and_newer_database_is_untouched(tmp_path):
    store = Store(tmp_path)
    with store.connection() as db:
        original = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    Store(tmp_path)
    with store.connection() as db:
        assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == original
    newer = tmp_path / "future"
    newer.mkdir()
    with sqlite3.connect(newer / "tavern.sqlite3") as db:
        db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema_version','9999')")
    with pytest.raises(ValueError, match="版本"):
        Store(newer)
    with sqlite3.connect(newer / "tavern.sqlite3") as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("meta",)]


def test_event_index_upgrade_counts_only_reclaimable_bytes_and_tracks_compaction(tmp_path):
    from tavern.storage.maintenance import cleanup, storage_report
    from tavern.storage.store import dump

    store = Store(tmp_path)
    card = store.import_card(b'{"name":"fixture"}')
    session = store.new_session(SessionCreate(card_id=card["id"]))
    tid, _ = store.create_turn(session["id"], TurnRequest(operation_id="legacy", expected_revision=0))
    store.set_turn(tid, status="committed")
    body = {"messages": ["中文正文 🕯" * 1000], "nested": {"detail_expired": True}}
    store.event(tid, "provider_request", body)
    store.event(tid, "usage", {"usage": {"prompt_tokens": 42}})
    store.event(tid, "story_tool", {"detail_expired": True, "message": "已清理"})
    with store.connection() as db:
        db.execute("UPDATE turns SET created=1")
        db.execute("DROP INDEX events_turn")
        db.execute("CREATE INDEX events_turn ON events(turn,seq)")
        db.execute("UPDATE meta SET value='48' WHERE key='schema_version'")
    events = store.events(tid)
    upgraded = Store(tmp_path)
    assert list(tmp_path.glob("before-upgrade-schema48-*.sqlite3"))
    assert upgraded.events(tid) == events
    chunk = {"text": "继续"}
    upgraded.event(tid, "text", chunk)
    expected = sum(len(dump(value).encode()) for value in (body, chunk))
    assert storage_report(upgraded)["reclaimable_bytes"] == expected
    cleanup(upgraded)
    assert storage_report(upgraded)["detail_bytes"] == 0
    assert upgraded.latest_usage(session["id"]) == {"prompt_tokens": 42}


@pytest.mark.parametrize("reranker", ["ready", "failed"])
async def test_recursive_admission_and_degradation_use_original_query(tmp_path, reranker):
    from tavern.search.retrieval import RetrievalEngine

    class Models:
        async def infer(self, purpose, action, pairs, settings, **kwargs):
            if reranker == "failed":
                raise TimeoutError("fixture offline")
            assert all(query == "港口" for query, _ in pairs)
            return [0.9 if "港口" in content else 0.1 for _, content in pairs]

    entries = [
        {"id": "port", "keys": ["港口"], "content": "港口连接钟塔和沙漠。"},
        {"id": "tower", "keys": ["钟塔"], "content": "钟塔负责港口导航。", "preventRecursion": True},
        {"id": "desert", "keys": ["沙漠"], "content": "沙漠深处有古墓。"},
        {"id": "noise", "keys": ["都"], "content": "都城的无关档案。"},
    ]
    cfg = Settings(retrieval={"channels": ["keyword"]})
    cfg.local_models.reranker_enabled = True
    engine = RetrievalEngine(Store(tmp_path), Models())
    result = await engine.prepare(
        {"character_book": {"entries": entries}}, [], "港口", {}, cfg, {"id": "test"}, "turn"
    )
    assert result["ids"] == (["port", "tower"] if reranker == "ready" else ["port"])
    assert "desert" not in result["ids"]
    assert any("递归" in d["reason"] for d in result["diagnostics"])


def test_storage_cleanup_preserves_story_branches_and_recoverable_failure(tmp_path):
    from tavern.storage.maintenance import cleanup, storage_report
    from tavern.story.activity import turn_items

    store = Store(tmp_path)
    card = store.import_card(json.dumps({"name": "测试", "first_mes": "开场"}).encode())
    session = store.new_session(SessionCreate(card_id=card["id"]))
    old, _ = store.create_turn(
        session["id"], TurnRequest(text="过去", operation_id="old", expected_revision=0)
    )
    store.set_turn(old, status="committed", draft="duplicate", preview="{}")
    with store.connection() as db:
        db.execute("UPDATE turns SET created=? WHERE id=?", (time.time() - 20 * 86400, old))
    store.event(old, "provider_request", {"purpose": "narrative", "messages": ["private"]})
    store.event(old, "text", {"text": "old"})
    activity = store.event(old, "story_assistant", {"content": "old reply"})
    terminal = store.event(old, "committed", {"message_id": session["head"]})
    runs = tmp_path / "runs" / f"{old}.kohakutr.drives"
    runs.mkdir(parents=True)
    (runs / "nested-log").write_text("private")
    failed, _ = store.create_turn(
        session["id"], TurnRequest(text="重试", operation_id="failed", expected_revision=0)
    )
    store.set_turn(failed, status="error", draft="recoverable")
    store.event(failed, "provider_request", {"messages": ["recoverable"]})
    with store.connection() as db:
        db.execute("UPDATE turns SET created=? WHERE id=?", (time.time() - 20 * 86400, failed))
    original = store.session(session["id"])["messages"]
    assert storage_report(store)["turns_to_compact"] == 1
    cleanup(store, vacuum=True)
    assert store.session(session["id"])["messages"] == original
    assert store.turn(failed)["draft"] == "recoverable"
    assert not runs.exists()
    assert store.turn(old)["preview"] is None
    assert store.events(old)[0]["payload"]["detail_expired"]
    replay = store.events(old, after=activity - 1, reader=True)
    assert [(e["seq"], e["kind"]) for e in replay] == [(activity, "detail_expired"), (terminal, "committed")]
    assert turn_items(store, session["id"], old, summary=True) == []
    assert store.work_turns(session["id"], limit=1)["total"] == 2
    assert len(store.work_turns(session["id"], limit=1)["items"]) == 1
    assert storage_report(store)["reclaimable_bytes"] == 0


def test_repeated_cleanup_skips_expired_research_and_keeps_unfinished_tasks(tmp_path):
    from tavern.novel.service import NovelService
    from tavern.storage.maintenance import cleanup

    store = Store(tmp_path)
    card = store.import_card(b'{"name":"book"}')
    sid = store.new_session(SessionCreate(card_id=card["id"]))["id"]
    research = NovelService(store)
    data = research.data
    data.configure(sid, 0, enabled=True, web_enabled=True, web_guidance="目录")
    config = research.snapshot_config(sid)
    ids = []
    for text in ("仅有进度", "已经退役", "暂停保留"):
        rid, _ = data.create(sid, text, 1, "", text, "", config)
        job = data.job(rid)
        job.update(status="paused", progress={"context": {"summary": text}})
        data.save(job, message={"role": "assistant", "content": text} if ids else None)
        if len(ids) < 2:
            data.destroy(rid)
        ids.append(rid)
    with store.connection() as db:
        db.execute("UPDATE novel_jobs SET created=0")
    assert cleanup(store)["novel_reclaimable_bytes"] > 0
    for rid in ids[:2]:
        assert data.job(rid)["progress"] == {"detail_expired": True}
        assert data.trace(rid) == []
    with store.connection() as db:
        db.execute("""CREATE TRIGGER no_repeated_cleanup BEFORE UPDATE OF progress ON novel_jobs
            BEGIN SELECT RAISE(ABORT,'unexpected progress change'); END""")
    assert cleanup(store)["novel_reclaimable_bytes"] == 0
    assert data.job(ids[2])["progress"]["context"]["summary"] == "暂停保留"
    assert data.trace(ids[2])[0]["message"]["content"] == "暂停保留"


def test_cleanup_preserves_latest_retry_input_after_a_settings_change(tmp_path):
    from tavern.storage.maintenance import cleanup, storage_report
    from tavern.story.lore_records import saved_input_ready

    store = Store(tmp_path)
    card = store.import_card(b'{"name":"Guide","first_mes":"Hello"}')
    session = store.new_session(SessionCreate(card_id=card["id"]))
    for text in ("previous", "latest"):
        tid, _ = store.create_turn(
            session["id"], TurnRequest(text=text, operation_id=text, expected_revision=0)
        )
        store.event(tid, "input_ready", {"message": {"id": text, "parent": session["head"], "raw": text}})
        store.stop_turn(tid, "error", "offline", {})
    with store.connection() as db:
        db.execute("UPDATE turns SET created=1")
    store.update_session(session["id"], 0, title="Renamed")
    # Equal timestamps must break ties exactly like the reader. Only the
    # latest attempt can restart against this head without its old settings.
    assert storage_report(store)["turns_to_compact"] == 1
    cleanup(store)
    assert store.turn(tid)["retry_head"] == session["head"]
    assert saved_input_ready(store, tid)["message"]["raw"] == "latest"


def test_storage_quota_evicts_details_and_obsolete_indexes_but_not_models(tmp_path):
    from tavern.storage.maintenance import cleanup, storage_report

    store = Store(tmp_path)
    cfg = store.settings()
    cfg.log_max_mib = cfg.retrieval_cache_max_mib = 1
    store.save_settings(cfg)
    card = store.import_card(json.dumps({"name": "测试", "first_mes": "开场"}).encode())
    session = store.new_session(SessionCreate(card_id=card["id"]))
    turn, _ = store.create_turn(session["id"], TurnRequest(operation_id="large", expected_revision=0))
    store.set_turn(turn, status="committed")
    store.event(turn, "provider_request", {"messages": ["x" * (2 * 1024**2)]})
    with store.connection() as db:
        db.execute("CREATE TABLE retrieval_vectors(key TEXT PRIMARY KEY,value TEXT)")
        db.execute("CREATE TABLE retrieval_collections(session TEXT PRIMARY KEY,keys TEXT)")
        db.execute("INSERT INTO retrieval_vectors VALUES ('old',?)", ("x" * 4096,))
        db.execute("INSERT INTO retrieval_vectors VALUES ('current',?)", ("x" * 4096,))
        db.execute("INSERT INTO retrieval_collections VALUES (?,?)", (session["id"], '["current"]'))
    models = tmp_path / "models"
    models.mkdir()
    (models / "weights").write_text("not disposable")
    report = storage_report(store)
    assert report["turns_to_compact"] == 1 and report["cache_items_to_remove"] == 1
    cleanup(store)
    assert storage_report(store)["remaining_detail_bytes"] < 1024**2
    with store.connection() as db:
        assert [r[0] for r in db.execute("SELECT key FROM retrieval_vectors")] == ["current"]
    assert (models / "weights").read_text() == "not disposable"
