"""Public editor conversation activity survives diagnostic-log retention."""

import json

PUBLIC_KINDS = (
    "started",
    "model_call",
    "usage",
    "text",
    "tool_started",
    "tool_finished",
    "completed",
    "error",
    "cancelled",
    "web_activity",
    "web_sources",
    "response_restarted",
)


def compact_text_events(db):
    """Coalesce idle streamed chunks without changing their visible text/order.

    Cleanup holds the write transaction and rejects active editor runs first.
    Keep the first sequence ID so a retained message stays at the same position.
    """
    # Find adjacent groups using only metadata. A second maintenance pass must
    # not load every old answer, and no group may cross a web or tool event.
    spans = db.execute("""
        WITH blocks AS (
            SELECT run,seq,kind,sum(kind!='text') OVER (PARTITION BY run ORDER BY seq) AS block
            FROM card_edit_events
        )
        SELECT run,min(seq),max(seq) FROM blocks WHERE kind='text'
        GROUP BY run,block HAVING count(*)>1
    """).fetchall()
    for run, first, last in spans:
        rows = db.execute(
            "SELECT payload FROM card_edit_events WHERE run=? AND seq BETWEEN ? AND ? ORDER BY seq",
            (run, first, last),
        )
        chunks = [json.loads(row[0]).get("text") for row in rows]
        if not all(isinstance(text, str) for text in chunks):
            continue  # Leave an older, incomplete activity record untouched.
        payload = json.dumps({"text": "".join(chunks)}, ensure_ascii=False)
        db.execute("UPDATE card_edit_events SET payload=? WHERE seq=?", (payload, first))
        db.execute(
            "DELETE FROM card_edit_events WHERE run=? AND seq>? AND seq<=? AND kind='text'",
            (run, first, last),
        )
