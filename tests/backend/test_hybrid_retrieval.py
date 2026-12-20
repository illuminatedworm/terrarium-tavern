import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from tavern.application.api import create_app
from tavern.core.models import Settings
from tavern.search.retrieval import RetrievalEngine, SparseIndex, fuse, lexical_recall, tokenize
from tavern.search.retrieval_config import RetrievalSettings
from tavern.search.retrieval_text import query_text


def test_query_does_not_scan_whole_history_and_uses_current_input():
    history = [{"id": "old", "model": "禁止旧剧情"}, {"id": "a", "retrieval_query": "港口 守卫"}]
    assert query_text(history, "新人物小舟", RetrievalSettings()) == "港口 守卫\n新人物小舟"
    assert query_text(history[:1], "新人物小舟", RetrievalSettings()) == "新人物小舟"
    # Ooc text joins the query, but an empty story part still falls back to recent history.
    fallback = query_text(history[:1], "", RetrievalSettings())
    assert fallback
    assert query_text(history[:1], "让小舟出场", RetrievalSettings(), "") == fallback + "\n让小舟出场"


def test_long_retrieval_input_keeps_its_tail():
    text = "开头" * 2000 + "尾部人物"
    assert query_text([], text, RetrievalSettings(input_chars=64)) == text


@pytest.fixture
def ranked_lookup(tmp_path):
    with closing(sqlite3.connect(":memory:")) as db:
        models = SimpleNamespace()
        engine = RetrievalEngine(SimpleNamespace(root=tmp_path, connection=lambda: db), models)
        cfg = Settings(local_models={"reranker_enabled": True}, retrieval={"channels": ["keyword"]})

        async def search(entries, text, score, *, history=(), snapshot=None):
            async def infer(purpose, action, pairs, settings, **kwargs):
                assert action == "rerank"
                return [score(query, body) for query, body in pairs]

            models.infer = infer
            return await engine.prepare(
                {"character_book": {"entries": entries}},
                history,
                text,
                snapshot or {},
                cfg,
                {"id": "story", "persona": "用户"},
                "turn",
                record_collection=False,
            )

        yield cfg, search


async def test_clue_selection_is_shared_by_keyword_and_rerank(ranked_lookup):
    cfg, search = ranked_lookup
    entries = [
        {"id": "old", "keys": ["朱雀桥"], "content": "朱雀桥在南门。"},
        {"id": "new", "keys": ["青石街"], "content": "青石街在北门。"},
    ]
    history = [{"role": "assistant", "id": "last", "retrieval_query": "朱雀桥的位置"}]

    def score(query, body):
        return 0.96 if body.split()[0] in query else 0.1

    follow = await search(entries, "建在哪座城门附近？", score, history=history)
    assert follow["ids"] == ["old"]
    switch = await search(entries, "先放下刚才的事，去青石街。", score, history=history)
    assert switch["ids"] == ["new"] and switch["query_sources"] == []
    assert "朱雀桥" not in switch["query"]
    both = await search(entries, "原计划还在。也请你查查青石街。", score, history=history)
    assert both["ids"] == ["new", "old"]
    assert both["evidence"]["old"]["query_source"] == "history"
    cfg.retrieval.query_lookback = 0
    assert (await search(entries, "原计划还在。也请你查查青石街。", score, history=history))["ids"] == ["new"]


async def test_facets_fill_missing_evidence_without_overriding_admission(ranked_lookup):
    from tavern.storage.store import new_snapshot
    from tavern.story.context import compile_window
    from tavern.story.lore import inject_lore

    cfg, search = ranked_lookup
    entries = [
        {"id": "tea", "keys": ["茶园"], "content": "茶园清明开门。"},
        {"id": "shop", "keys": ["书铺"], "content": "书铺掌柜姓陆。"},
        {
            "id": "locked",
            "keys": ["书铺"],
            "secondary_keys": ["茶园"],
            "selectiveLogic": 2,
            "content": "禁止注入的书铺。",
        },
    ]
    doc = {"character_book": {"entries": entries}}
    session = {"id": "story", "messages": [], "persona": "用户"}
    text = "茶园什么时候开放？\n书铺掌柜姓什么？"

    def score(query, body):
        assert "禁止注入" not in body
        return 0.95 if "\n" not in query or "茶园" in body else 0.1

    result = await search(entries, text, score)
    assert result["ids"] == ["tea", "shop"]
    assert result["evidence"]["shop"]["primary_score"] == 0.1
    snap = new_snapshot()
    inject_lore(doc, session, [], snap, text, cfg, "turn", "input", result, set())
    compiled = compile_window(doc, session, [], snap, text, cfg, [], input_id="input")
    messages = str(compiled["messages"])
    assert "茶园清明开门" in messages and "书铺掌柜姓陆" in messages and "禁止注入" not in messages
    assert (await search(entries, text, score, snapshot={"lore": {"shop": {"present": True}}}))["ids"] == [
        "tea"
    ]
    cfg.retrieval.facet_rerank = False
    assert (await search(entries, text, score))["ids"] == ["tea"]


async def test_zero_hits_only_split_independent_questions_and_respect_higher_floor(ranked_lookup):
    cfg, search = ranked_lookup
    entries = [
        {"id": "a", "keys": ["南桥"], "content": "南桥收过路费。"},
        {"id": "b", "keys": ["旧街"], "content": "旧街有旅馆。"},
    ]

    def score(query, body):
        if "南桥" in query and "旧街" in query:
            return 0.05
        return 0.98 if "南桥" in body else 0.87

    cfg.retrieval.rerank_min_score = 0.9
    pair = await search(entries, "南桥收多少钱？\n旧街有旅馆吗？", score)
    assert pair["ids"] == ["a"]
    scene = await search(entries, "我经过南桥拐进旧街。\n那里有旅馆吗？", score)
    assert not scene["ids"] and not scene.get("supplements")


async def test_transient_reranker_failure_does_not_cache_unreviewed_admission(ranked_lookup):
    _, search = ranked_lookup
    entries = [{"id": "port", "keys": ["港口"], "content": "港口连接钟塔。"}]

    def unavailable(query, body):
        raise RuntimeError("busy")

    degraded = await search(entries, "港口", unavailable)
    assert degraded["ids"] == ["port"]
    retried = await search(entries, "港口", lambda query, body: 0.1)
    assert retried["ids"] == []


def test_tokenizers_load_only_the_language_resources_needed(monkeypatch):
    from tavern.search import retrieval
    from tavern.search.japanese_dictionary import DictionaryUnavailable

    real_chinese = retrieval.chinese_tokenizer
    calls = []

    def chinese():
        calls.append("chinese")
        return real_chinese()

    monkeypatch.setattr(retrieval, "chinese_tokenizer", chinese)
    retrieval._tokenize.cache_clear()
    assert "lighthouse" in tokenize("The Lighthouse")
    assert not calls
    assert "灯塔" in tokenize("来到灯塔寻找守卫")
    assert calls
    with pytest.raises(DictionaryUnavailable):
        tokenize("灯台で船を待つ")
    # A Japanese worldbook needs the same resource even when the input is English;
    # missing data must escape the broad BM25 degradation handler.
    with pytest.raises(DictionaryUnavailable):
        retrieval.lexical_recall(
            {
                "character_book": {
                    "entries": [{"id": "ja", "keys": ["lighthouse"], "content": "灯台で船を待つ"}]
                }
            },
            [],
            "lighthouse",
            {},
            Settings(),
            {"id": "s"},
            "t",
        )


def test_bm25_finds_content_without_keywords():
    index = SparseIndex(
        [
            {"id": "a", "keys": ["门锁"], "content": "银色钥匙打开灯塔的门"},
            {"id": "b", "keys": ["云朵"], "content": "红色山谷里有花"},
        ],
        RetrievalSettings(),
    )
    assert index.search("银色钥匙 灯塔", RetrievalSettings())[0][0] == "a"


def test_title_retrieval_toggle_uses_comment_then_name():
    entries = [
        {"id": "a", "keys": ["门锁"], "comment": "", "name": "银色钥匙", "content": "红色山谷里有花"},
        {"id": "b", "keys": ["云朵"], "comment": "灯塔守卫", "name": "银色钥匙", "content": "蓝色海面"},
    ]
    on, off = RetrievalSettings(), RetrievalSettings(title_in_retrieval=False)
    assert SparseIndex(entries, on).search("银色钥匙", on)[0] == ["a"]
    assert SparseIndex(entries, off).search("银色钥匙", off)[0] == []


def test_fusion_ignores_score_scale_and_deduplicates():
    entries = [{"id": str(i)} for i in range(3)]
    assert fuse({"keyword": ["0", "1"], "bm25": ["1", "2"]}, entries, RetrievalSettings())[0] == "1"
    assert fuse({"bm25": ["2", "0"]}, entries, RetrievalSettings()) == ["2", "0"]


def test_hybrid_obeys_secondary_and_timeline_and_disabled_constraints():
    entries = [
        {"id": str(i), "keys": ["never"], "content": "银色钥匙打开灯塔的门", **values}
        for i, values in enumerate(
            [{}, {"secondary_keys": ["许可"], "selective": True}, {"enabled": False}, {"timelines": ["过去"]}]
        )
    ]
    doc = {"character_book": {"entries": entries}}
    result = lexical_recall(
        doc,
        [],
        "银色钥匙 灯塔",
        {"state": {"世界": {"当前时间线": "现在"}}},
        Settings(lore_recursive=False),
        {"id": "s", "persona": "用户"},
        "t",
    )
    assert result["rankings"]["bm25"] == ["0"]


async def test_neural_missing_degrades_and_does_not_download(tmp_path):
    app = create_app(tmp_path)
    service = app.state.service
    settings = Settings(retrieval=RetrievalSettings(channels=["embedding"]))
    result = await service.retrieval.prepare(
        {"character_book": {"entries": [{"id": "a", "keys": ["灯塔"], "content": "灯塔设定"}]}},
        [],
        "灯塔",
        {"state": {}},
        settings,
        {"id": "s"},
        "t",
    )
    assert result["ids"] == ["a"]
    assert result["diagnostics"]
    assert not service.local_models.jobs
    assert not (tmp_path / "models").exists()
    await service.close()


def stalled_worker(pipe):
    import time

    time.sleep(30)


async def test_timeout_terminates_worker_and_requires_explicit_rewarm(tmp_path):
    import multiprocessing as mp

    from tavern.search.local_models import LocalModelManager
    from tavern.search.retrieval import digest
    from tavern.storage.store import Store

    manager = LocalModelManager(Store(tmp_path))
    settings = Settings()
    parent, child = mp.get_context("spawn").Pipe()
    process = mp.get_context("spawn").Process(target=stalled_worker, args=(child,), daemon=True)
    process.start()
    child.close()
    manager.host = (process, {"embedding": parent})
    for purpose in ("embedding", "reranker"):
        manager.loaded[purpose] = digest(getattr(settings.local_models, purpose).model_dump())
        manager.ready.add(purpose)
    try:
        with pytest.raises(TimeoutError):
            await manager.infer("embedding", "embed", ["query"], settings, timeout=0.05)
        assert not process.is_alive()
        # Both purposes share the terminated host process, so both need an explicit rewarm.
        assert manager.host is None and not manager.ready and not manager.loaded
        with pytest.raises(RuntimeError, match="预热"):
            await manager.infer("embedding", "embed", ["query"], settings, timeout=0.05)
    finally:
        await manager.close()


async def test_reported_model_error_keeps_sibling_model_warm(tmp_path):

    from tavern.search.local_models import LocalModelManager
    from tavern.search.retrieval import digest
    from tavern.storage.store import Store

    manager = LocalModelManager(Store(tmp_path))
    settings = Settings()
    pipe = SimpleNamespace(send=lambda payload: None, poll=lambda: True, recv=lambda: {"error": "CUDA OOM"})
    process = SimpleNamespace(is_alive=lambda: True)
    host = manager.host = (process, {"embedding": pipe, "reranker": pipe})
    for purpose in ("embedding", "reranker"):
        manager.loaded[purpose] = digest(getattr(settings.local_models, purpose).model_dump())
        manager.ready.add(purpose)
    with pytest.raises(RuntimeError, match="CUDA OOM"):
        await manager.infer("reranker", "rerank", [["q", "d"]], settings, timeout=1)
    assert manager.host is host
    assert manager.ready == {"embedding"} and set(manager.loaded) == {"embedding"}


async def test_changed_and_deleted_entries_are_not_served_from_stale_indexes(tmp_path):
    from tavern.storage.store import new_snapshot
    from tavern.story.context import compile_window
    from tavern.story.lore import inject_lore

    app = create_app(tmp_path)
    engine = app.state.service.retrieval
    settings = Settings()
    doc = {"character_book": {"entries": [{"id": "a", "keys": ["银钥匙"], "content": "银钥匙打开门"}]}}
    try:
        first = await engine.prepare(doc, [], "银钥匙", {}, settings, {"id": "s"}, "first")
        assert first["ids"] == ["a"]
        doc["character_book"]["entries"] = [{"id": "b", "keys": ["火山"], "content": "岩浆喷发"}]
        changed = await engine.prepare(doc, [], "银钥匙", {}, settings, {"id": "s"}, "second")
        assert "a" not in changed["ids"]
        doc["character_book"]["entries"] = []
        deleted = await engine.prepare(doc, [], "火山", {}, settings, {"id": "s"}, "third")
        assert deleted["ids"] == []
        # Scope macros must have the same values in the prebuilt index,
        # live retrieval and the eventual frozen model input.
        doc["character_book"]["entries"] = [
            {"id": "c", "keys": [], "content": "location {{get_character_variable::place}} tail"}
        ]
        session = {"id": "s", "messages": [], "persona": "User"}
        snapshot = new_snapshot()
        snapshot["scopes"]["character"] = {"place": "Lighthouse"}
        await engine.prepare(doc, [], "", snapshot, settings, session, "index", index_only=True)
        result = await engine.prepare(doc, [], "Lighthouse", snapshot, settings, session, "same")
        assert result["ids"] == ["c"]
        inject_lore(doc, session, [], snapshot, "Lighthouse", settings, "same", "input", result, set())
        snapshot["scopes"]["character"]["place"] = "Mountain"
        compiled = compile_window(doc, session, [], snapshot, "Lighthouse", settings, [], input_id="input")
        assert "location Lighthouse tail" in str(compiled["messages"])
        changed = await engine.prepare(
            doc, [], "Lighthouse", {"scopes": snapshot["scopes"]}, settings, session, "same"
        )
        assert not changed["ids"]
    finally:
        await app.state.service.close()


async def test_windowed_recall_uses_absolute_turn_for_cooldown(tmp_path):
    app = create_app(tmp_path)
    try:
        document = {
            "character_book": {
                "entries": [{"id": "e", "keys": ["灯塔"], "content": "灯塔守卫", "cooldown": 1}]
            }
        }
        history = [{"id": "recent", "role": "assistant", "model": "继续", "retrieval_query": ""}]
        result = await app.state.service.retrieval.prepare(
            document,
            history,
            "灯塔",
            {"lore": {"e": {"present": False, "removed_at": 20}}},
            Settings(),
            {"id": "s"},
            "t",
            turn_number=25,
        )
        assert result["ids"] == ["e"]
    finally:
        await app.state.service.close()


def test_bm25_rejects_character_only_and_weak_relative_winners():
    config = RetrievalSettings()
    index = SparseIndex([{"id": "a", "content": "cathedral mountain"}], config)
    assert index.search("catastrophe", config)[0] == []
    assert index.search("mountain ocean river forest desert glacier", config)[0] == []
    assert index.search("mountain", config)[0] == ["a"]


async def test_index_job_publishes_incremental_counts(tmp_path, monkeypatch):
    import asyncio
    import threading

    app = create_app(tmp_path)
    manager = app.state.service.local_models
    engine = app.state.service.retrieval
    started_second = asyncio.Event()
    finish_second = asyncio.Event()
    calls = 0
    main_thread, indexed = threading.get_ident(), manager._indexed
    lookups = []

    def check_keys(keys):
        assert threading.get_ident() != main_thread
        lookups.append(keys)
        return indexed(keys)

    monkeypatch.setattr(manager, "_indexed", check_keys)

    async def infer(*args, **kwargs):
        nonlocal calls
        assert kwargs["timeout"] == 180
        calls += 1
        if calls == 2:
            started_second.set()
            await finish_second.wait()
        return [{"fragments": ["test"], "vectors": [[1.0]]}]

    monkeypatch.setattr(manager, "status", lambda settings: {"models": {"embedding": {"ready": True}}})
    monkeypatch.setattr(manager, "infer", infer)
    try:
        settings = Settings()
        settings.retrieval.index_timeout = 180
        missing = [("one", {"id": "a"}), ("two", {"id": "b"})]
        queued = manager.schedule_index(engine, missing, settings)
        task = manager.tasks[queued["id"]]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert queued["status"] == "cancelled"
        job = manager.schedule_index(engine, missing, settings)
        await asyncio.wait_for(started_second.wait(), 2)
        assert job["completed_entries"] == 1
        assert job["total_entries"] == 2
        with manager.store.connection() as db:
            assert db.execute("SELECT count(*) FROM retrieval_vectors").fetchone()[0] == 1
        entries = [entry for _, entry in missing]
        partial, absent = engine.dense_vectors(entries, ["one", "two"], "cfg", "s")
        assert absent == missing[1:] and partial[0][0] == "a"
        overlap = manager.schedule_index(engine, absent, settings)
        finish_second.set()
        await asyncio.gather(manager.tasks[job["id"]], manager.tasks[overlap["id"]])
        assert calls == 2 and overlap["status"] == "complete"
        assert lookups == [["one", "two"], ["two"]]
        complete, absent = engine.dense_vectors(entries, ["one", "two"], "cfg", "s")
        assert not absent and [key for key, _ in complete] == ["a", "b"]
        assert complete[0][1] is partial[0][1]
        assert complete[1][1]["vectors"].tolist() == [[1.0]]
        assert job["completed_entries"] == 2
        assert job["status"] == "complete"
    finally:
        await app.state.service.close()


async def test_cancelled_vector_write_settles_before_an_overlapping_job_reuses_it(tmp_path, monkeypatch):
    import asyncio
    import threading

    app = create_app(tmp_path)
    manager, engine = app.state.service.local_models, app.state.service.retrieval
    loop, writing, checked = asyncio.get_running_loop(), asyncio.Event(), asyncio.Event()
    release = threading.Event()
    persist, indexed = manager._store_vectors, manager._indexed
    calls = []

    async def infer(purpose, action, data, settings, **kwargs):
        calls.append(data[0]["id"])
        return [{"fragments": ["test"], "vectors": [[1.0]]}]

    def save(key, value):
        loop.call_soon_threadsafe(writing.set)
        assert release.wait(2)
        persist(key, value)

    def read(keys):
        cached = indexed(keys)
        if keys == ["one"]:
            assert not cached
            loop.call_soon_threadsafe(checked.set)
        return cached

    monkeypatch.setattr(manager, "status", lambda settings: {"models": {"embedding": {"ready": True}}})
    monkeypatch.setattr(manager, "infer", infer)
    monkeypatch.setattr(manager, "_store_vectors", save)
    monkeypatch.setattr(manager, "_indexed", read)
    missing = [("one", {"id": "a"}), ("two", {"id": "b"})]
    settings = Settings()
    try:
        first = manager.schedule_index(engine, missing, settings)
        await asyncio.wait_for(writing.wait(), 1)
        second = manager.schedule_index(engine, missing[:1], settings)
        await asyncio.wait_for(checked.wait(), 1)
        task = manager.tasks[first["id"]]
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        await asyncio.gather(task, manager.tasks[second["id"]])
        assert first["status"] == "cancelled" and second["status"] == "complete"
        assert calls == ["a"] and indexed(["one", "two"]) == {"one"}
    finally:
        release.set()
        await app.state.service.close()
