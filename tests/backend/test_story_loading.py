import asyncio
import sqlite3
import threading
from contextlib import contextmanager

from httpx import ASGITransport, AsyncClient

from tavern.application.api import create_app
from tavern.core.models import SessionCreate, TurnRequest
from tavern.storage.store import Store


def test_turn_preparation_and_commit_skip_draft_and_pending_columns(tmp_path, monkeypatch):
    store = Store(tmp_path)
    card = store.import_card(b'{"name":"Test","first_mes":"Hello"}')
    session = store.new_session(SessionCreate(card_id=card["id"]))
    sid = session["id"]
    request = TurnRequest(operation_id="loading", expected_revision=0)
    tid, _ = store.create_turn(sid, request)
    store.set_turn(tid, status="running", draft="preview")
    reads = set()
    connection = store.connection

    def observe(action, table, column, *_):
        if action == sqlite3.SQLITE_READ and table == "turns":
            reads.add(column)
        return sqlite3.SQLITE_OK

    @contextmanager
    def tracked():
        with connection() as db:
            db.set_authorizer(observe)
            yield db

    monkeypatch.setattr(store, "connection", tracked)
    assert not store.session(sid, view="preview")["opening_editable"]
    assert not store.session(sid, for_turn=request)["opening_editable"]
    before = session["snapshot"]
    messages = [
        {
            "id": mid,
            "parent": parent,
            "role": role,
            "raw": text,
            "model": text,
            "display": text,
            "snapshot": before,
        }
        for mid, parent, role, text in (
            ("u", session["head"], "user", "Hi"),
            ("a", "u", "assistant", "Hello"),
        )
    ]
    store.commit_turn(tid, {"messages": messages, "before": before})
    assert "status" in reads and not {"draft", "pending"} & reads
    assert store.session(sid, view="reader")["turns"][0]["draft"] == "preview"
    assert "draft" in reads


async def test_slow_preview_does_not_block_other_requests(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    store = app.state.store
    card = store.import_card(b'{"name":"Test","first_mes":"Hello"}')
    session = store.new_session(SessionCreate(card_id=card["id"]))
    started, release = threading.Event(), threading.Event()

    def slow_compile(*args, **kwargs):
        started.set()
        assert release.wait(5), "Preview blocked the event loop"
        return {"tokens": 123, "messages": [], "trace": []}

    monkeypatch.setattr("tavern.story.context.compile_window", slow_compile)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as api:
            preview = asyncio.create_task(api.post(f"/api/sessions/{session['id']}/preview", json={}))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                response = await asyncio.wait_for(api.get("/api/sessions"), 1)
                assert response.status_code == 200
                assert not preview.done()
            finally:
                release.set()
                result = await preview
            assert result.status_code == 200
            assert result.json()["tokens"] == 123
    finally:
        release.set()
        await app.state.service.close()
