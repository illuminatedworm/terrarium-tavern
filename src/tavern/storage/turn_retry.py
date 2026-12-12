"""The story head against which a failed input can be submitted again."""

# Both the turn detail and log retention need this anchor. A settings edit
# invalidates saved model progress, but the input can still be sent afresh.
# The enclosing turns table is aliased as t.
RETRY_HEAD = """CASE WHEN json_extract(t.request,'$.mode')='regenerate'
    THEN json_extract(t.request,'$.message_id')
    ELSE (SELECT json_extract(payload,'$.message.parent') FROM events
          WHERE turn=t.id AND kind='input_ready' ORDER BY seq DESC LIMIT 1)
    END"""
