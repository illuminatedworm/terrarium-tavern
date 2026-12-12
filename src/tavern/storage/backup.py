"""Portable backup/restore. Restore only into a new empty directory."""

import hashlib
import json
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path, PurePosixPath

from tavern.storage.store import Store

FOLDERS = ("blobs", "dependencies", "runs")
MANIFEST = "backup-manifest.json"
DATABASE = "tavern.sqlite3"


def _within_limits(archive: zipfile.ZipFile) -> bool:
    infos = archive.infolist()
    return len(infos) <= 100_000 and sum(i.file_size for i in infos) <= 4 * 1024**3


def _snapshot(store: Store, dbfile: Path) -> None:
    # Use the same SQLite read snapshot for the activity checks and the copy.
    with store.connection() as db:
        db.execute("BEGIN")
        if db.execute("SELECT 1 FROM advisor_runs WHERE status IN ('queued','running')").fetchone():
            raise ValueError("请等待参谋 agent 结束或停止后备份")
        if db.execute("SELECT 1 FROM card_edit_runs WHERE status IN ('queued','running')").fetchone():
            raise ValueError("请等待制卡 agent 任务完成后备份")
        if db.execute("SELECT 1 FROM turns WHERE status IN ('queued','running')").fetchone():
            raise ValueError("请等待当前回合完成后备份")
        with closing(sqlite3.connect(dbfile)) as target:
            db.backup(target)


def backup(store: Store, destination: Path) -> bool:
    """Create a complete ZIP and report whether the CLI can restore it."""
    if destination.exists():
        raise ValueError("备份目标已存在，请使用新文件名")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as temporary:
        dbfile = Path(temporary) / DATABASE
        _snapshot(store, dbfile)
        files = {DATABASE: dbfile}
        base = store.root.resolve()
        for folder in FOLDERS:
            root = store.root / folder
            for path in root.rglob("*"):
                if path.is_file() and not path.name.endswith(("-wal", "-shm")):
                    if not path.resolve().is_relative_to(base / folder):
                        raise ValueError(f"备份路径超出数据目录：{path}")
                    files[path.relative_to(store.root).as_posix()] = path
        manifest = {}
        with zipfile.ZipFile(destination, "x", zipfile.ZIP_DEFLATED) as archive:
            for name, path in files.items():
                # Hash the same stream that we archive, even for multi-GiB databases.
                checksum = hashlib.sha256()
                info = zipfile.ZipInfo.from_file(path, name)
                info.compress_type = zipfile.ZIP_DEFLATED
                with path.open("rb") as source, archive.open(info, "w") as target:
                    while chunk := source.read(1024 * 1024):
                        checksum.update(chunk)
                        target.write(chunk)
                manifest[name] = checksum.hexdigest()
            archive.writestr(MANIFEST, json.dumps({"version": 1, "files": manifest}))
            return _within_limits(archive)


def restore(source: Path, destination: Path):
    if destination.exists() and any(destination.iterdir()):
        raise ValueError("恢复目标必须是新的空目录，不会覆盖已有剧情")
    with zipfile.ZipFile(source) as archive:
        if not _within_limits(archive):
            raise ValueError("备份大小超限")
        names = archive.namelist()
        if MANIFEST not in names or len(set(names)) != len(names):
            raise ValueError("备份缺少清单或包含重复文件")
        manifest = json.loads(archive.read(MANIFEST))
        if not isinstance(manifest, dict) or manifest.get("version") != 1:
            raise ValueError("不支持的备份版本")
        files = manifest.get("files")
        if not isinstance(files, dict) or DATABASE not in files:
            raise ValueError("备份缺少数据库")
        if set(files) != set(names) - {MANIFEST}:
            raise ValueError("备份文件与清单不符")
        for name, digest in files.items():
            path = PurePosixPath(name)
            if (
                (name != DATABASE and (len(path.parts) < 2 or path.parts[0] not in FOLDERS))
                or path.as_posix() != name
                or ".." in path.parts
                or "\\" in name
                or ":" in name
                or ".chatgpt" in path.parts
            ):
                raise ValueError("备份包含非法路径")
            with archive.open(name) as entry:
                if hashlib.file_digest(entry, "sha256").hexdigest() != digest:
                    raise ValueError("备份校验失败")
        # Validate all entries before writing any restored data.
        destination.mkdir(parents=True, exist_ok=True)
        for name in files:
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(name) as entry, target.open("xb") as output:
                shutil.copyfileobj(entry, output)
    return Store(destination)
