"""Transactional removal of complete stories and their owned database records."""

import sqlite3
from pathlib import Path

from tavern.storage.retrieval_cleanup import prune_orphan_retrieval


def runs_directory(root: Path) -> Path:
    expected = root.resolve() / "runs"
    if expected.resolve() != expected:
        raise ValueError("会话运行文件目录不能重定向到其他位置")
    return expected


def run_owner(name: str) -> str:
    return name.split(".", 1)[0].removesuffix("-maintenance")


def exclusive_sources(db: sqlite3.Connection, root: Path, sid: str) -> list[Path]:
    """Only a user's explicit story deletion retires its last reference-file copies."""
    from tavern.novel.source import directory

    folders = []
    for (source,) in db.execute(
        "SELECT source FROM novel_source_history WHERE session=? "
        "EXCEPT SELECT source FROM novel_source_history WHERE session<>?",
        (sid, sid),
    ):
        folder = directory(root, source)
        if folder.resolve() != directory(root.resolve(), source):
            raise ValueError("参考文件副本目录不能重定向到其他位置")
        folders.append(folder)
    return folders


def release_sources(folders: list[Path]) -> None:
    from tavern.novel.source import FILES

    for folder in folders:
        if not folder.exists():
            continue  # A portable package can omit the actual reference file.
        for name in FILES:
            (folder / name).unlink(missing_ok=True)
        if not any(folder.iterdir()):
            folder.rmdir()


def delete_session_rows(db: sqlite3.Connection, predicate: str, parameters: tuple[object, ...] = ()) -> None:
    """Use a caller-owned transaction and a fixed internal session predicate."""
    selected = f"SELECT id FROM sessions WHERE {predicate}"
    turns = f"SELECT id FROM turns WHERE session IN ({selected})"
    for table in ("changes", "events"):
        db.execute(f"DELETE FROM {table} WHERE turn IN ({turns})", parameters)
    for table in ("turns", "story_trace", "context_operations", "messages"):
        db.execute(f"DELETE FROM {table} WHERE session IN ({selected})", parameters)
    db.execute(f"DELETE FROM sent_cache_breakpoints WHERE owner IN ({selected})", parameters)
    db.execute(
        f"DELETE FROM context_token_samples WHERE owner IN ("
        f"SELECT 'novel:' || id FROM novel_jobs WHERE session IN ({selected}) "
        f"UNION ALL SELECT 'story:' || id FROM sessions WHERE {predicate} "
        f"UNION ALL SELECT 'advisor:' || id FROM sessions WHERE {predicate})",
        parameters * 3,
    )
    # Advisor and novel rows and adapter preferences follow their owning session.
    db.execute(f"DELETE FROM sessions WHERE {predicate}", parameters)
    prune_orphan_retrieval(db)
