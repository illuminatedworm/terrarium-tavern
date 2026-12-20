import runpy
import sys
import zipfile
from io import BytesIO
from pathlib import Path

import pytest

from tavern.core.models import SessionCreate, TurnRequest
from tavern.storage.backup import backup, restore
from tavern.storage.store import Store, dump, uid


@pytest.fixture
def offline(monkeypatch):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    return runpy.run_path("clear-conversations.py")


@pytest.mark.parametrize("schema", [8, 45])
def test_offline_clear_removes_stories_before_migrating_inline_documents(tmp_path, offline, schema):
    from tavern.character.card_author_store import EditorStore
    from tavern.novel.source import directory, import_file
    from tavern.novel.storage import NovelStore
    from tavern.storage.legacy_story import OLD_STORY_KEY

    source, recovery = tmp_path / "source", tmp_path / "backup"
    staged = recovery / "prepared"
    store = Store(source)
    card = store.import_card(b'{"name":"shared","first_mes":"opening"}')
    draft = EditorStore(store).create_conversation("keep")
    session = store.new_session(SessionCreate(card_id=card["id"]))
    book = uid()
    NovelStore(store).bind(
        session["id"], 0, book, import_file(source, book, BytesIO(b"Reference"), "book.txt")
    )
    store.fork_session(session["id"], session["head"], 0)
    tid, _ = store.create_turn(session["id"], TurnRequest(operation_id="test", expected_revision=0))
    store.set_turn(tid, status="awaiting_review")
    store.event(tid, "text", {"text": "draft"})
    (source / "runs").mkdir(exist_ok=True)
    (source / "runs" / f"{tid}.json").write_bytes(b"diagnostic")
    snapshot = {**session["snapshot"], "content": {"document": card["document"]}}
    with store.connection() as db:
        db.execute("UPDATE messages SET snapshot=?", (dump(snapshot),))
        if schema == 8:
            db.execute(f"ALTER TABLE sessions ADD COLUMN agent_mode TEXT DEFAULT '{OLD_STORY_KEY}'")
        db.execute("UPDATE meta SET value=? WHERE key='schema_version'", (str(schema),))
    if schema == 8:
        with pytest.raises(ValueError, match="整轮重试"):
            Store(source)
    offline["copy_data"](source, staged)
    offline["clear_staged"](staged, recovery)
    cleared = Store(staged)
    assert not cleared.sessions() and cleared.card(card["id"]) == card
    assert EditorStore(cleared).conversation(draft["id"])["title"] == "keep"
    assert (staged / "blobs" / card["original"]).is_file()
    assert not directory(staged, book).exists() and directory(source, book).exists()
    assert not (staged / "runs" / f"{tid}.json").exists()
    assert not list(staged.glob("before-*.sqlite3"))
    assert list(recovery.glob(f"before-upgrade-schema{schema}-*.sqlite3"))
    assert offline["inspect_data"](source)["sessions"] == 2


def test_offline_clear_rolls_back_unrelated_deletion_before_releasing_assets(tmp_path, offline):
    recovery = tmp_path / "backup"
    store = Store(recovery / "prepared")
    card = store.import_card(b'{"name":"protected","first_mes":"opening"}')
    session = store.new_session(SessionCreate(card_id=card["id"]))
    manifest = store.card_manifest_path(session["card_data"])
    manifest.parent.mkdir(exist_ok=True)
    manifest.write_bytes(b'{"resources":{},"scripts":{}}')
    with store.connection() as db:
        db.execute("CREATE TRIGGER unexpected AFTER DELETE ON sessions BEGIN DELETE FROM cards; END")
    with pytest.raises(ValueError, match="非剧情资料"):
        offline["clear_staged"](store.root, recovery)
    assert store.session(session["id"]) == session
    assert store.card(card["id"]) == card and manifest.is_file()


def test_backup_restore_preserves_cards_and_rejects_overwrite(tmp_path):
    store = Store(tmp_path / "source")
    card = store.import_card(Path("samples/雾港来信.json").read_bytes())
    session = store.new_session(SessionCreate(card_id=card["id"]))
    archive = tmp_path / "backup.zip"
    assert backup(store, archive)
    restored = restore(archive, tmp_path / "restored")
    assert restored.card(card["id"]) == store.card(card["id"])
    assert restored.session(session["id"]) == store.session(session["id"])
    with pytest.raises(ValueError):
        restore(archive, tmp_path / "restored")
    # A missing asset must fail before publishing even a valid database.
    broken = tmp_path / "incomplete.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(broken, "x") as dest:
        for name in ("backup-manifest.json", "tavern.sqlite3"):
            dest.writestr(name, source.read(name))
    with pytest.raises(ValueError, match="清单"):
        restore(broken, tmp_path / "incomplete")
    assert not (tmp_path / "incomplete").exists()


def test_backup_restore_preserves_story_assets_after_card_deletion(tmp_path):
    store = Store(tmp_path / "source")
    card = store.import_card(Path("samples/雾港来信.json").read_bytes())
    session = store.new_session(SessionCreate(card_id=card["id"]))
    store.delete_card(card["id"])
    archive = tmp_path / "backup.zip"
    backup(store, archive)
    restored = restore(archive, tmp_path / "restored")
    assert restored.cards() == []
    assert restored.session_card(session["id"]) == store.session_card(session["id"])
    assert (restored.root / "blobs" / card["original"]).read_bytes() == (
        store.root / "blobs" / card["original"]
    ).read_bytes()
