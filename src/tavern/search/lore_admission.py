"""Evidence gates shared by normal, recursive and degraded lexical retrieval.

These are explainable rules, not calibrated probabilities. Ranking never grants
admission by itself. A common/body-only short key cannot establish a subject.
"""

import re

from tavern.search.retrieval_text import normalized

_MIXED = re.compile(
    r"别|不要|不是|不想|不查|除了|以外|之外|排除|而非|以[前后]|同时|顺便|再[查找]|对[比照]|关系|一起|分别|和|与|还有|以及|或者|两[人份个位]|[,，、。？?！!；;\n]"
)
_LOOKUP = re.compile(
    r"介绍|条目|资料|记录|设定|档案|履历|传记|生平|简介|词条|那一篇|那一页|那一条|专页|图鉴|专章|概况"
)
_TAIL = re.compile(
    r"(?:本人|自己|有关|那一?|这[个名]?|专属|一|单独|个人|独立|专门|的|人物|角色|地点|场景|团体|活动|剧情|资料|记录|介绍|设定|档案|"
    r"履历|传记|生平|简介|条目|词条|图鉴|专章|篇|页|概况|条|卡|给我看看|给我看|给我|就好|就行|即可|调出来|翻出来|找出来|发给我|找给我|出来)*+"
)


def direct_lookup(text: str, result: dict) -> bool:
    """Only narrow an explicit single-object lookup, never promote a rejected candidate."""
    ids = result["ids"]
    ranks = result["rankings"]
    scores = result.get("rerank_scores")
    if not ids or not scores or ids[0] not in ranks.get("keyword", ()):
        return False
    target = ids[0]
    if len(ids) > 1 and scores[target] == scores[ids[1]]:
        return False
    if not any(target in ranks.get(ch, ())[:3] for ch in ("bm25", "embedding")):
        return False
    clean = text.strip().rstrip("。！!.")
    if _MIXED.search(clean) or not _LOOKUP.search(clean):
        return False
    # Reuse the actual case, regex, title and word-boundary checks. An alias
    # contained in the full name is not another subject.
    keys = {}
    for eid, item in result["evidence"].items():
        for hit in item["keyword_hits"]:
            key = hit["key"]
            if not hit["subject"] or hit.get("pattern"):
                continue
            name = normalized(key)
            if len(name) >= 3:
                keys.setdefault(name, set()).add(eid)
    if not keys:
        return False
    name = max(keys, key=len)
    raw = normalized(clean)
    # A suffix like “院长的档案” refers to another subject even if the
    # school itself scores first. Only a direct request may discard others.
    return (
        keys[name] == {target}
        and all(k in name for k in keys)
        and raw.count(name) == 1
        and _TAIL.fullmatch(raw.partition(name)[2]) is not None
    )


def keyword_evidence(entries, query, user_input, config, frequencies):
    from tavern.conversation.context import matches
    from tavern.search.retrieval import retrieval_title

    accepted, evidence = set(), {}
    for entry in entries:
        heading = None
        hits, useful = [], []
        for key in entry.get("keys", []):
            if not matches(key, query, entry):
                continue
            explicit = key.startswith("/") and key.rfind("/") > 0
            explicit |= bool(entry.get("use_regex") and re.search(r"[\^$*+?{}\[\]|()]", key))
            common = (
                frequencies[key.casefold()] >= 3 and frequencies[key.casefold()] / max(1, len(entries)) > 0.1
            )
            if heading is None:
                heading = retrieval_title(entry, config) + " " + entry["content"].split("\n", 1)[0]
            subject = matches(key, heading, entry)
            item = {
                "key": key,
                "source": "input" if matches(key, user_input, entry) else "clue",
                "subject": subject,
                "common": common,
            }
            if explicit or (entry.get("use_regex") and ("." in key or "\\" in key)):
                item["pattern"] = True
            hits.append(item)
            if explicit or (len(key.strip()) >= 2 and (subject or not common)):
                useful.append(item)
        evidence[entry["id"]] = {"keyword_hits": hits, "lexical_admitted": bool(useful)}
        if useful:
            accepted.add(entry["id"])
    return accepted, evidence


def recursive_candidates(entries, accepted, examined, depth):
    """Expand only this request's admitted seeds; frozen history is never a seed."""
    from tavern.conversation.context import matches

    by_id = {e["id"]: e for e in entries}
    parents = [by_id[eid] for eid in accepted if eid in by_id and not by_id[eid].get("preventRecursion")]
    found = {}
    for entry in entries:
        if entry["id"] in examined or entry.get("excludeRecursion"):
            continue
        sources = [
            p["id"]
            for p in parents
            if any(matches(k, p.get("content", ""), entry) for k in entry.get("keys", []))
        ]
        if sources:
            found[entry["id"]] = {"recursive_parents": sources, "recursion_depth": depth}
    return found
