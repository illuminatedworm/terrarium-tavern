"""Worldbook retrieval: admission, fusion and content-addressed indexes."""

import asyncio
import hashlib
import json
import math
import re
import threading
import time
import unicodedata
from collections import Counter, OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any

from pydantic import TypeAdapter

from tavern.character.cards import lore_title
from tavern.core.async_io import run_io
from tavern.search.japanese_dictionary import DictionaryUnavailable, JapaneseDictionary, dictionary_path
from tavern.search.retrieval_text import continues, facets, plan_query, query_input

# Decode the existing JSON directly in Pydantic's native parser. Keep the same
# float32 conversion as newly inferred embeddings on all supported platforms.
_vector_record = TypeAdapter(dict[str, Any])
_token_lock = threading.Lock()
_keyword_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="lore-keyword")
STOP_WORDS = frozenset(
    (
        "a an the of to in on at is are was were be by for from with and or "
        "who what where which how can does do its it only that this as "
        "的 了 在 是 和 与 及 谁 什么 哪里 怎么 哪种 哪个 能 有 把 用 会 "
        "の に は を で が と へ も から だけ する いる なる ある こと もの"
    ).split()
)


@lru_cache(maxsize=1)
def chinese_tokenizer():
    import jieba

    chinese = jieba.Tokenizer()
    chinese.initialize()
    return chinese


@lru_cache(maxsize=2)
def japanese_tokenizer(path):
    from sudachipy import dictionary, tokenizer

    return dictionary.Dictionary(dict=path).create(), tokenizer.Tokenizer.SplitMode.B


def tokenize(text):
    words, used_japanese = _tokenize(text)
    # All ready dictionaries have identical pinned bytes. Cached words can be
    # shared, but never let another store borrow readiness. Keeping normalization
    # inside the cache also avoids rescanning large documents on every cache hit.
    if used_japanese:
        dictionary_path()
    return words


@lru_cache(maxsize=16384)
def _tokenize(text):
    text = unicodedata.normalize("NFKC", text).lower()
    path = dictionary_path() if re.search(r"[\u3040-\u30ff]", text) else ""
    words = []
    with _token_lock:
        for span in re.findall(r"[\u3400-\u9fff\u3040-\u30ffー]+|[^\W_]+", text):
            if re.search(r"[\u3040-\u30ff]", span):
                japanese, mode = japanese_tokenizer(path)
                words.extend(
                    t.normalized_form()
                    for t in japanese.tokenize(span, mode)
                    if t.part_of_speech()[0] not in ("助詞", "助動詞", "補助記号")
                )
            elif re.search(r"[\u3400-\u9fff]", span):
                words.extend(chinese_tokenizer().cut_for_search(span))
            else:
                words.append(span)
    return tuple(w for w in words if w.strip() and w not in STOP_WORDS), bool(path)


def grams(text):
    spans = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).lower())
    return [s[i : i + 2] for s in spans for i in range(len(s) - 1)]


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def retrieval_title(entry, config):
    return lore_title(entry) if config.title_in_retrieval else ""


def entry_order(entry):
    eid = str(entry["id"])
    return (
        entry.get("insertion_order", entry.get("order", 100)),
        (0, int(eid)) if eid.isdecimal() else (1, eid),
    )


class BM25:
    def __init__(self, documents):
        self.lengths = []
        self.postings = defaultdict(list)
        for index, tokens in enumerate(documents):
            self.lengths.append(len(tokens))
            for term, count in Counter(tokens).items():
                self.postings[term].append((index, count))
        self.average = sum(self.lengths) / max(1, len(self.lengths)) or 1

    def eligible(self, terms: set[str], min_coverage: float) -> set[int]:
        # Each posting records a distinct term/fragment pair. Counting them
        # directly avoids tokenizing every fragment sharing even one bigram.
        counts = defaultdict(int)
        informative = set()
        for term in terms:
            posting = self.postings.get(term, ())
            rare = len(posting) < 3 or len(posting) <= len(self.lengths) * 0.25
            for index, _ in posting:
                counts[index] += 1
                if rare:
                    informative.add(index)
        return {i for i in informative if counts[i] / len(terms) >= min_coverage}

    def score(self, query, k1, b):
        scores = defaultdict(float)
        size = len(self.lengths)
        for term in set(query):
            posting = self.postings.get(term, [])
            idf = math.log(1 + (size - len(posting) + 0.5) / (len(posting) + 0.5))
            for index, count in posting:
                scores[index] += (
                    idf * count * (k1 + 1) / (count + k1 * (1 - b + b * self.lengths[index] / self.average))
                )
        return scores


class SparseIndex:
    def __init__(self, entries, config):
        self.order = {e["id"]: entry_order(e) for e in entries}
        self.fragments = []
        self.uses_japanese = False

        def index_tokens(text):
            words, japanese = _tokenize(text)
            if japanese and not self.uses_japanese:
                dictionary_path()
                self.uses_japanese = True
            return words

        for entry in entries:
            title = " ".join([retrieval_title(entry, config), *entry.get("keys", [])])
            tokens = index_tokens(entry.get("content", ""))
            stride = config.chunk_tokens - config.chunk_overlap
            for start in range(0, max(1, len(tokens)), stride):
                text = title + " " + " ".join(tokens[start : start + config.chunk_tokens])
                self.fragments.append({"id": entry["id"], "text": text})
        self.words = BM25(index_tokens(f["text"]) for f in self.fragments)
        self.characters = BM25(grams(f["text"]) for f in self.fragments)

    def search(self, query, config):
        # A shared index must not let another data directory borrow readiness.
        if self.uses_japanese:
            dictionary_path()
        query_tokens = {token for token in tokenize(query) if len(token) >= 2 or token.isdigit()}
        eligible = self.words.eligible(query_tokens, config.bm25_min_coverage)
        if not eligible:
            return [], {}
        # Keep the original normalization across all fragments, including
        # relative winners without independent lexical evidence.
        words = self.words.score(query_tokens, config.bm25_k1, config.bm25_b)
        chars = self.characters.score(grams(query), config.bm25_k1, config.bm25_b)
        wm, cm = max(words.values(), default=1), max(chars.values(), default=1)
        scores = defaultdict(float)
        for i in eligible:
            score = (1 - config.gram_weight) * words.get(i, 0) / wm + config.gram_weight * chars.get(
                i, 0
            ) / cm
            eid = self.fragments[i]["id"]
            scores[eid] = max(scores[eid], score)
        scores = {eid: score for eid, score in scores.items() if score >= config.bm25_min_score}
        return sorted(scores, key=lambda eid: (-scores[eid], self.order[eid])), scores


_indexes = OrderedDict()
_index_lock = threading.Lock()


def sparse_key(entries, config):
    return digest(
        [entries, config.chunk_tokens, config.chunk_overlap, config.title_in_retrieval, "jieba-sudachi-v1"]
    )


def sparse_index(entries, config, *, key=None):
    if key is None:
        key = sparse_key(entries, config)
    with _index_lock:
        if key not in _indexes:
            _indexes[key] = SparseIndex(entries, config)
        elif _indexes[key].uses_japanese:
            dictionary_path()
        _indexes.move_to_end(key)
        while len(_indexes) > 16:
            _indexes.popitem(last=False)
        return key, _indexes[key]


def fuse(rankings, entries, config):
    if len(rankings) == 1:
        return list(next(iter(rankings.values())))[: config.fusion_count]
    scores = defaultdict(float)
    for channel, ids in rankings.items():
        for rank, eid in enumerate(dict.fromkeys(ids), 1):
            scores[eid] += config.weights.get(channel, 1) / (config.rrf_k + rank)
    by_id = {e["id"]: e for e in entries}
    return sorted(scores, key=lambda eid: (-scores[eid], entry_order(by_id[eid])))[: config.fusion_count]


def fusion_scores(rankings, config):
    scores = defaultdict(float)
    for channel, ids in rankings.items():
        for rank, eid in enumerate(dict.fromkeys(ids), 1):
            scores[eid] += config.weights.get(channel, 1) / (config.rrf_k + rank)
    return dict(scores)


def index_entries(document, state, persona, *, scopes=None, rows=None):
    from tavern.character.cards import card_view, is_initvar, lore_entries
    from tavern.conversation.context import get_path, macros

    timeline = get_path(state, "世界.当前时间线", "")
    card = card_view(document)
    if rows is None:
        rows = lore_entries(document, "narrative", read_only=True)
    return [
        dict(e, content=macros(e.get("content", ""), card, persona, state, scopes))
        for e in rows
        if e["enabled"]
        and not e.get("constant")
        and not is_initvar(e)
        and (
            not timeline
            or not e.get("timelines")
            or timeline in ([e["timelines"]] if isinstance(e["timelines"], str) else e["timelines"])
        )
    ]


class _Recall:
    """One turn's immutable sources. Only the ranking query varies between direct passes."""

    def __init__(self, document, history, user_input, snapshot, settings, session, seed, turn_number, story):
        from tavern.character.cards import lore_entries
        from tavern.conversation.context import get_path

        self.document = document
        self.input = user_input
        self.settings = settings
        self.config = cfg = settings.retrieval
        self.seed = seed
        self.lore = snapshot.get("lore", {})
        self.retained = {r["id"] for r in snapshot.get("lore_injections", [])} | {
            eid for eid, v in self.lore.items() if isinstance(v, dict) and v.get("present")
        }
        state = snapshot.get("state", {})
        rows = lore_entries(document, "narrative", read_only=True)
        self.gate_args = dict(
            session_id=session.get("id", ""),
            turn_number=turn_number,
            timeline=get_path(state, "世界.当前时间线", ""),
            retained=self.retained,
            title_heading=cfg.title_in_retrieval,
        )
        self.rows = {e["id"]: e for e in rows}
        self.entries = index_entries(
            document, state, session.get("persona", ""), scopes=snapshot.get("scopes"), rows=rows
        )
        self.frequencies = Counter(k.casefold() for e in self.entries for k in set(e["keys"]))
        self.by_id = {e["id"]: e for e in self.entries}
        self.plan = plan_query(
            history, user_input, cfg, story, self.entries, rerank=settings.local_models.reranker_enabled
        )
        # Keep positions for the author's scan depth. Source selection also applies
        # to keyword scans, especially active recall with lookback disabled.
        selected = set(self.plan.sources)
        self.clues = [
            {"id": m["id"], "role": m["role"], "model": m["retrieval_query"] if m["id"] in selected else ""}
            for m in history
        ]
        if self.clues and self.plan.route == "follow" and not selected:
            self.clues[-1]["model"] = self.plan.primary
        self.sparse = None
        self.index_key = sparse_key(self.entries, cfg) if "bm25" in cfg.channels else None
        self.keywords = None
        self.examined = set()
        self.degraded = False

    def activate(self, ids=None):
        from tavern.conversation.context import activate_lore

        # A subquery must never change the input used to roll cooldown,
        # satisfy a negative secondary condition, or change the parent message.
        rows = self.rows.values() if ids is None else (self.rows[i] for i in ids)
        found, notes, _ = activate_lore(
            self.document,
            self.clues,
            self.input,
            self.lore,
            self.seed,
            **self.gate_args,
            prepared_entries=rows,
            retrieval={"ids": ids} if ids is not None else None,
            query=self.plan.query,
        )
        return found, notes

    def gate(self, result):
        ranks = result["rankings"]
        ids = list(dict.fromkeys(i for group in ranks.values() for i in group))
        eligible, notes = self.activate(ids)
        allowed = {e["id"] for e in eligible}
        result["diagnostics"].extend(n for n in notes if n["id"] not in allowed)
        result["rankings"] = {
            name: [i for i in group if i in allowed][: self.config.candidate_count]
            for name, group in ranks.items()
        }
        self.examined.update(i for group in result["rankings"].values() for i in group)

    def _keyword_scan(self):
        from tavern.conversation.context import matches

        start = time.perf_counter()
        found, notes = self.activate()

        def priority(entry):
            heading = retrieval_title(entry, self.config) + " " + entry["content"].split("\n", 1)[0]
            subject = any(matches(k, heading, entry) and matches(k, self.input, entry) for k in entry["keys"])
            return (
                not entry["direct_mention"],
                not subject,
                -max(map(len, entry["matched_keys"]), default=0),
                entry_order(entry),
            )

        found = sorted(
            (e for e in found if not e.get("constant") and e["id"] not in self.retained), key=priority
        )
        return [e["id"] for e in found], notes, round((time.perf_counter() - start) * 1000, 2)

    def lexical(self, query, *, cached_only=False):
        from tavern.search.lore_admission import keyword_evidence

        cfg = self.config
        lexical_ids, evidence = keyword_evidence(self.entries, query, self.input, cfg, self.frequencies)
        ranks, notes, timings, scores = {}, [], {}, {}
        future = _keyword_pool.submit(self._keyword_scan) if self.keywords is None else None
        if "bm25" in cfg.channels:
            bm_start = time.perf_counter()
            try:
                if self.sparse is None:
                    if cached_only:
                        with _index_lock:
                            self.sparse = _indexes.get(self.index_key)
                        if self.sparse is None:
                            raise ValueError("当前世界书索引未准备，只读预览不建立索引")
                    else:
                        _, self.sparse = sparse_index(self.entries, cfg, key=self.index_key)
                ranks["bm25"], scores = self.sparse.search(query, cfg)
            except DictionaryUnavailable:
                raise
            except Exception as exc:
                notes.append({"reason": "BM25 召回降级", "detail": str(exc)})
            timings["bm25"] = round((time.perf_counter() - bm_start) * 1000, 2)
        if future is not None:
            self.keywords = future.result()
        found, keyword_notes, keyword_ms = self.keywords
        keyword = [eid for eid in found if eid in lexical_ids]
        if future is not None:
            notes.extend(
                {"id": eid, "reason": "关键词缺少明确主体或有效词汇证据，未注入"}
                for eid in found
                if eid not in lexical_ids and evidence[eid]["keyword_hits"]
            )
            included = set(keyword) | self.retained
            notes.extend(n for n in keyword_notes if n["id"] not in included)
        if "keyword" in cfg.channels:
            ranks["keyword"] = keyword
        timings["keyword"] = keyword_ms if future is not None else 0
        return {
            "query": query,
            "rankings": ranks,
            "keyword_only": cfg.channels == ["keyword"],
            "evidence": evidence,
            "bm25_scores": scores,
            "lexical_ids": sorted(lexical_ids),
            "channel_ms": timings,
            "query_sources": list(self.plan.sources),
            "keyword": keyword,
            "diagnostics": notes,
        }


def lexical_recall(
    document,
    history,
    user_input,
    snapshot,
    settings,
    session,
    seed,
    *,
    cached_only=False,
    turn_number=None,
    story=None,
):
    recall = _Recall(document, history, user_input, snapshot, settings, session, seed, turn_number, story)
    result = recall.lexical(recall.plan.query, cached_only=cached_only)
    result["entries"] = recall.entries
    recall.gate(result)
    return result


class RetrievalEngine:
    def __init__(self, store, models):
        self.store, self.models = store, models
        self.dictionary = JapaneseDictionary(store.root, lambda: store.settings_document().shared.network)
        self.cache = OrderedDict()
        self.dense_cache = OrderedDict()
        self._vector_lock = asyncio.Lock()
        with store.connection() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS retrieval_vectors (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS retrieval_indexes (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS retrieval_collections (session TEXT PRIMARY KEY, keys TEXT NOT NULL)"
            )

    def dense_vectors(self, entries, keys, config_key, sid):
        """Reuse unchanged entries, including while this source is only partly indexed."""
        import numpy as np

        collection = (sid, config_key)
        cached = self.dense_cache.get(collection, {})
        current = {key: cached[key] for key in keys if key in cached}
        if wanted := list(dict.fromkeys(key for key in keys if key not in current)):
            # Probe the primary key for each distinct miss in one statement.
            # Stream rows to avoid retaining a second copy of the vector JSON.
            with self.store.connection() as db:
                for key, raw in db.execute(
                    "SELECT v.key,v.value FROM json_each(?) k CROSS JOIN retrieval_vectors v ON v.key=k.value",
                    (json.dumps(wanted),),
                ):
                    value = _vector_record.validate_json(raw)
                    value["vectors"] = np.asarray(value["vectors"], dtype=np.float32)
                    current[key] = value
        vectors, missing = [], []
        for entry, key in zip(entries, keys, strict=True):
            if key in current:
                vectors.append((entry["id"], current[key]))
            else:
                missing.append((key, entry))
        self.dense_cache[collection] = current
        self.dense_cache.move_to_end(collection)
        while len(self.dense_cache) > 4:
            self.dense_cache.popitem(last=False)
        return vectors, missing

    def _persist_sparse(self, key, entries, sparse):
        # Only fragment contents matter. An extra query must not rewrite an index
        # or replace the live collection with a different shortlist configuration.
        with self.store.connection() as db:
            if not db.execute("SELECT 1 FROM retrieval_indexes WHERE key=?", (key,)).fetchone():
                db.execute(
                    "INSERT OR IGNORE INTO retrieval_indexes VALUES (?,?)",
                    (
                        key,
                        json.dumps(
                            {"entries": [e["id"] for e in entries], "fragments": sparse.fragments},
                            ensure_ascii=False,
                        ),
                    ),
                )

    async def clear_caches(self) -> None:
        async with self._vector_lock:
            self.cache.clear()
            self.dense_cache.clear()

    def _load_vectors(self, entries, settings, sid, index_key, record_collection):
        config = settings.retrieval
        use_vectors = "embedding" in config.channels
        vector_keys = []
        if use_vectors:
            config_key = digest(
                [
                    settings.local_models.embedding.model_dump(),
                    self.models.revision(settings),
                    config.chunk_tokens,
                    config.chunk_overlap,
                    config.title_in_retrieval,
                ]
            )
            vector_keys = [digest([config_key, entry]) for entry in entries]
        if record_collection:
            keys = [index_key, *vector_keys] if index_key else vector_keys
            encoded_keys = json.dumps(keys)
            with self.store.connection() as db:
                # Even a no-op UPSERT takes the writer lock. Read first on the common
                # unchanged path. Still check ownership in the write after a deletion.
                if not db.execute(
                    "SELECT 1 FROM retrieval_collections WHERE session=? AND keys=?", (sid, encoded_keys)
                ).fetchone():
                    db.execute(
                        """INSERT INTO retrieval_collections(session,keys)
                        SELECT ?,? WHERE EXISTS (SELECT 1 FROM sessions WHERE id=?)
                        ON CONFLICT(session) DO UPDATE SET keys=excluded.keys
                        WHERE retrieval_collections.keys != excluded.keys""",
                        (sid, encoded_keys, sid),
                    )
        if not use_vectors:
            return None
        return self.dense_vectors(entries, vector_keys, config_key, sid)

    async def _vectors(self, entries, settings, sid, index_key, record_collection, notes):
        # Load and publish a complete cache snapshot before scheduling model work
        # on the owning event loop. Cancellation must not release this lock early.
        async with self._vector_lock:
            loaded = await run_io(self._load_vectors, entries, settings, sid, index_key, record_collection)
        if loaded is None:
            return None
        vectors, missing = loaded
        if missing:
            self.models.schedule_index(self, missing, settings)
            notes.append(
                {
                    "reason": "世界书向量索引尚未完整就绪，该通道暂时降级；构建完成后原子切换",
                    "missing": len(missing),
                }
            )
            return None
        return dict(vectors)

    async def _embed(self, query, settings):
        start = time.perf_counter()
        try:
            value = await self.models.infer(
                "embedding",
                "embed",
                [query],
                settings,
                timeout=settings.retrieval.embedding_timeout,
                query=True,
            )
            return value[0], None, round((time.perf_counter() - start) * 1000, 2)
        except Exception as exc:
            return None, exc, round((time.perf_counter() - start) * 1000, 2)

    @staticmethod
    def _similarity(result, recall, vectors, query):
        import numpy as np

        q = np.asarray(query)
        similarities = {i: value["vectors"] @ q for i, value in vectors.items()}
        scores = {i: float(v.max()) for i, v in similarities.items()}
        scores = {i: s for i, s in scores.items() if s >= recall.config.embedding_min_similarity}
        result["embedding_scores"] = scores
        result["rankings"]["embedding"] = sorted(
            scores, key=lambda i: (-scores[i], entry_order(recall.by_id[i]))
        )
        return similarities

    async def _direct(self, recall: _Recall, query: str, vectors, *, supplement=False):
        cfg = recall.config
        settings = recall.settings
        lexical = self.dictionary.run(recall.lexical, query)
        similarities = None
        if vectors:
            result, (q, error, ms) = await asyncio.gather(lexical, self._embed(query, settings))
            result["channel_ms"]["embedding_query"] = ms
            try:
                if error:
                    raise error
                similarities = await run_io(self._similarity, result, recall, vectors, q)
            except Exception as exc:
                result["diagnostics"].append({"reason": "向量召回降级", "detail": str(exc)})
        else:
            result = await lexical
        ranks = result["rankings"]
        complete = set(ranks) == set(cfg.channels)
        if not ranks:
            ranks["keyword"] = result["keyword"]
            result["diagnostics"].append({"reason": "选定通道不可用，使用关键词应急召回"})
        recall.gate(result)
        ranks = result["rankings"]
        result["fusion_method"] = "single" if len(ranks) == 1 else "weighted_rrf"
        if len(ranks) > 1:
            result["fusion_scores"] = fusion_scores(ranks, cfg)
        ids = fuse(ranks, recall.entries, cfg)
        if supplement:
            ids = ids[:4]
        result["ids"] = ids

        # Fragment selection is query-specific. Defer sorting until after eligibility
        # and fusion: auxiliary passes need at most four documents, not the book.
        if similarities is not None:
            import numpy as np

            take = settings.local_models.rerank_fragments
            result["fragment_hits"] = {
                i: [vectors[i]["fragments"][int(j)] for j in np.argsort(-similarities[i])[:take]] for i in ids
            }
        if settings.local_models.reranker_enabled and ids and (not supplement or complete):
            start = time.perf_counter()
            pairs = []
            for i in ids:
                e = recall.by_id[i]
                document = result.get("fragment_hits", {}).get(i) or " ".join(
                    [retrieval_title(e, cfg), *e.get("keys", []), e["content"]]
                )
                pairs.append([query, document])
            try:
                values = await self.models.infer(
                    "reranker", "rerank", pairs, settings, timeout=cfg.rerank_timeout
                )
                scores = dict(zip(ids, values, strict=True))
            except Exception as exc:
                complete = False
                supported = set(result["lexical_ids"]) | set(result["bm25_scores"])
                result["ids"] = [i for i in ids if i in supported]
                result["diagnostics"].append({"reason": "重排不可用，仅保留独立词法证据", "detail": str(exc)})
            else:
                result["rerank_scores"] = scores
                ids.sort(key=lambda i: (-scores[i], entry_order(recall.by_id[i])))
                result["ids"] = [i for i in ids if scores[i] >= cfg.rerank_min_score]
                result["diagnostics"].extend(
                    {"id": i, "reason": "重排相关性低于阈值，未注入", "score": scores[i]}
                    for i in ids
                    if scores[i] < cfg.rerank_min_score
                )
            result["channel_ms"]["reranker"] = round((time.perf_counter() - start) * 1000, 2)
        if not complete:
            recall.degraded = True
        return result, complete

    async def _supplement(self, recall: _Recall, result, vectors):
        plan = recall.plan
        ids = result["ids"]
        cap = min(recall.settings.lore_max_entries, recall.config.fusion_count)
        if plan.route == "both":
            if cap == 1 and ids:
                return
            queries = (plan.prior,)
            source = "history"
        elif plan.route in ("plain", "current") and recall.config.facet_rerank and len(ids) < cap:
            queries = facets(plan.primary, len(ids))
            source = "facet"
        else:
            return
        # Evaluate all direct evidence before closing admission. The secondary
        # floor can only be stricter than the user's configured rerank floor.
        floor = max(0.85, recall.config.rerank_min_score)
        for index, query in enumerate(queries, 1):
            part, ok = await self._direct(recall, query, vectors, supplement=True)
            scores = part.get("rerank_scores", {})
            record = {"source": source, "query": query, "scores": scores, "channel_ms": part["channel_ms"]}
            result.setdefault("supplements", []).append(record)
            if not ok:
                result["diagnostics"].append(
                    {
                        "reason": "补充检索通道降级，停止补充",
                        "detail": [d for d in part["diagnostics"] if "id" not in d],
                    }
                )
                break
            candidates = part["ids"]
            if not candidates:
                continue
            winner = candidates[0]
            if scores[winner] < floor or (len(candidates) > 1 and scores[winner] == scores[candidates[1]]):
                record["reason"] = "补充得分不足或首位并列"
                continue
            if winner in ids:
                if source != "history" or winner == ids[0]:
                    continue
                # The old subject may already rank below the injection limit.
                # Reserve its place immediately after the current top result.
                ids.remove(winner)
                record["prioritized"] = winner
            else:
                record["added"] = winner
            if source == "history":
                ids.insert(1, winner)
                del ids[recall.config.fusion_count :]
            else:
                ids.append(winner)
            # Keep the primary score as evidence, and report the score that
            # actually earned admission in the final result.
            rerank_scores = result.setdefault("rerank_scores", {})
            result["evidence"][winner] = dict(
                part["evidence"][winner],
                query_source=source,
                query_index=index,
                admitted=True,
                channels=[name for name, hits in part["rankings"].items() if winner in hits],
                bm25_score=part["bm25_scores"].get(winner),
                embedding_score=part.get("embedding_scores", {}).get(winner),
                rerank_score=scores[winner],
                primary_score=rerank_scores.get(winner),
            )
            rerank_scores[winner] = scores[winner]
            result["keyword_only"] = False
            result["diagnostics"] = [note for note in result["diagnostics"] if note.get("id") != winner]
            if "fragment_hits" in part:
                result.setdefault("fragment_hits", {})[winner] = part["fragment_hits"][winner]
            if len(ids) >= cap:
                break

    async def _expand(self, recall: _Recall, result):
        from tavern.search.lore_admission import recursive_candidates

        settings = recall.settings
        cfg = recall.config
        frontier = result["ids"][:]
        # A rejected candidate from any direct pass cannot return via recursion.
        for depth in range(1, settings.lore_recursion_depth + 1):
            if not frontier or len(result["ids"]) >= cfg.fusion_count:
                break
            expanded = recursive_candidates(recall.entries, frontier, recall.examined, depth)
            ids = list(expanded)[: cfg.candidate_count]
            if not ids:
                break
            recall.examined.update(ids)
            eligible, notes = recall.activate(ids)
            allowed = {e["id"] for e in eligible}
            result["diagnostics"].extend(notes)
            ids = [i for i in ids if i in allowed]
            supported = set(result["lexical_ids"]) | set(result["bm25_scores"])
            accepted = [i for i in ids if i in supported]
            if settings.local_models.reranker_enabled and ids:
                try:
                    scores = await self.models.infer(
                        "reranker",
                        "rerank",
                        [[recall.plan.query, recall.by_id[i]["content"]] for i in ids],
                        settings,
                        timeout=cfg.rerank_timeout,
                    )
                    scored = dict(zip(ids, scores, strict=True))
                except Exception as exc:
                    recall.degraded = True
                    result["diagnostics"].append(
                        {"reason": "递归重排不可用，仅保留独立词法证据", "detail": str(exc)}
                    )
                else:
                    result.setdefault("rerank_scores", {}).update(scored)
                    accepted = [i for i in ids if scored[i] >= cfg.rerank_min_score]
                    accepted.sort(key=lambda i: -scored[i])
            for i in ids:
                result["evidence"][i].update(expanded[i])
                if i not in accepted:
                    result["diagnostics"].append({"id": i, "reason": "递归候选与原始查询相关性不足，未注入"})
            frontier = accepted[: cfg.fusion_count - len(result["ids"])]
            result["ids"].extend(frontier)

    async def prepare(
        self,
        document,
        history,
        user_input,
        snapshot,
        settings,
        session,
        seed,
        *,
        turn_number=None,
        index_only=False,
        record_collection=True,
        ooc="",
    ):
        """Recall lore. Only story and index operations record live cache references."""
        from tavern.search.lore_admission import direct_lookup

        started = time.perf_counter()
        cfg = settings.retrieval
        sid = session.get("id", "")
        if index_only:
            entries = await self.dictionary.run(
                index_entries,
                document,
                snapshot.get("state", {}),
                session.get("persona", ""),
                scopes=snapshot.get("scopes"),
            )
        else:
            story, user_input = user_input, query_input(user_input, ooc)
            turn_number = (
                turn_number or sum(m["role"] == "user" for m in session.get("messages", history)) + 1
            )
            key = digest(
                [
                    document,
                    [(m["id"], m.get("retrieval_query", "")) for m in history],
                    history[-1].get("model", history[-1].get("raw", ""))
                    if history and continues(story)
                    else None,
                    user_input,
                    story,
                    # Only these snapshot fields affect expansion and admission.
                    # The full snapshot can include a second copy of the book,
                    # all frozen bodies, and the entire compacted story.
                    snapshot.get("state", {}),
                    snapshot.get("scopes"),
                    snapshot.get("lore", {}),
                    [row["id"] for row in snapshot.get("lore_injections", ())],
                    cfg.model_dump(),
                    settings.local_models.model_dump(),
                    settings.lore_recursive,
                    settings.lore_recursion_depth,
                    settings.lore_max_entries,
                    sid,
                    session.get("persona"),
                    seed,
                    turn_number,
                    record_collection,
                ]
            )
            if key in self.cache:
                return self.cache[key]
            recall = await self.dictionary.run(
                _Recall, document, history, user_input, snapshot, settings, session, seed, turn_number, story
            )
            entries = recall.entries
        notes = []
        if index_only:
            index_key = None
            if "bm25" in cfg.channels:
                index_key, sparse = await self.dictionary.run(sparse_index, entries, cfg)
                await run_io(self._persist_sparse, index_key, entries, sparse)
            await self._vectors(entries, settings, sid, index_key, record_collection, notes)
            return {"diagnostics": notes, "channel_ms": {}}
        try:
            vectors = await self._vectors(entries, settings, sid, recall.index_key, record_collection, notes)
        except Exception as exc:
            if "embedding" not in cfg.channels:
                raise
            vectors = None
            notes.append({"reason": "向量召回降级", "detail": str(exc)})
        plan = recall.plan
        result, complete = await self._direct(recall, plan.primary, vectors)
        if recall.sparse is not None:
            await run_io(self._persist_sparse, recall.index_key, entries, recall.sparse)
        result["diagnostics"].extend(notes)
        result["query"] = plan.query
        result["query_route"] = plan.route
        if plan.prior:
            result["primary_query"] = plan.primary
        focused = complete and plan.route in ("plain", "current") and direct_lookup(plan.primary, result)
        if focused:
            result["diagnostics"].extend(
                {"id": i, "reason": "明确查档，仅保留指定主体"} for i in result["ids"][1:]
            )
            del result["ids"][1:]
            result["evidence"][result["ids"][0]]["direct_lookup"] = True
        else:
            if complete and settings.local_models.reranker_enabled:
                await self._supplement(recall, result, vectors)
            if settings.lore_recursive:
                await self._expand(recall, result)
        for i in result["ids"]:
            evidence = result["evidence"][i]
            if evidence.get("admitted"):
                continue
            evidence.update(
                channels=[n for n, hits in result["rankings"].items() if i in hits],
                admitted=True,
                bm25_score=result["bm25_scores"].get(i),
                embedding_score=result.get("embedding_scores", {}).get(i),
                rerank_score=result.get("rerank_scores", {}).get(i),
            )
        if "fragment_hits" in result:
            result["fragment_hits"] = {
                i: result["fragment_hits"][i] for i in result["ids"] if i in result["fragment_hits"]
            }
        result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 2)
        # The final gate uses original author flags and expands admitted
        # bodies once. Do not keep a copy of every entry per cached query.
        result["entries"] = [recall.rows[i] for i in result["ids"]]
        if not recall.degraded:
            self.cache[key] = result
            while len(self.cache) > 32:
                self.cache.popitem(last=False)
        return result
