"""Bounded, opt-in HTTP evidence, independent of story/recovery state."""

import json
import re
import uuid
import zipfile
from collections.abc import Collection
from pathlib import Path
from time import time
from typing import TYPE_CHECKING

from tavern.storage.legacy_story import OLD_STORY_KEY, RETIRED_STORY_KEY
from tavern.storage.session_deletion import runs_directory

if TYPE_CHECKING:
    from tavern.core.models import Settings
    from tavern.core.settings import SharedSettings

MAX_RECORDS = 100
BODY_LIMIT = 8 * 1024**2


class RequestDebugLog:
    def __init__(self, data_root: Path, settings: "Settings | SharedSettings"):
        self.root = runs_directory(data_root) / "request-debug"
        if self.root.resolve() != self.root:
            raise ValueError("请求调试记录目录不能重定向到其他位置")
        self.days, self.max_bytes = settings.log_retention_days, settings.log_max_mib * 1024**2

    def path(self, identity: str) -> Path:
        path = self.root / (uuid.UUID(identity).hex + ".zip")
        if path.is_symlink() or not path.resolve().is_relative_to(self.root):
            raise ValueError("请求调试记录路径无效")
        return path

    def entries(self, suffix: str = "zip") -> list[Path]:
        return [
            p
            for p in self.root.glob("*." + suffix)
            if re.fullmatch(r"[0-9a-f]{32}", p.stem) and not p.is_symlink() and p.is_file()
        ]

    def _published(self):
        for path in self.entries():
            try:
                size = path.stat().st_size
                metadata = self._metadata(path)
            except FileNotFoundError:
                # An idle cleanup can expire the archive after enumeration.
                continue
            yield path, metadata, size

    def records(self, offset: int = 0) -> list[dict]:
        return self.page(offset)[0]

    def page(self, offset: int) -> tuple[list[dict], int]:
        records = []
        for _, metadata, size in self._published():
            # Normalize the list entry while keeping the downloadable HTTP archive intact.
            if metadata.get("purpose") in (OLD_STORY_KEY, RETIRED_STORY_KEY):
                metadata["purpose"] = "story"
            records.append({**metadata, "bytes": size})
        records.sort(key=lambda r: (r["created"], r["id"]), reverse=True)
        return records[offset : offset + MAX_RECORDS], len(records)

    @staticmethod
    def _metadata(path: Path) -> dict:
        with zipfile.ZipFile(path) as archive:
            return json.loads(archive.read("metadata.json"))

    @staticmethod
    def _protected(metadata: dict, protected: Collection[str]) -> bool:
        return (metadata.get("turn_id") or "").split(":", 1)[0] in protected

    def plan(self, protected: Collection[str] = ()) -> tuple[list[Path], dict[str, int]]:
        entries = []
        protected_paths = set()
        total = protected_bytes = 0
        for path, metadata, size in self._published():
            entries.append((metadata["created"], path, size))
            total += size
            if self._protected(metadata, protected):
                protected_paths.add(path)
                protected_bytes += size
        # Backup restore changes filesystem timestamps; the recorded request
        # time must still determine ordering and expiry.
        entries.sort(reverse=True)
        kept, count, remove = protected_bytes, len(protected_paths), []
        cutoff = time() - self.days * 86400
        for created, path, size in entries:
            if path in protected_paths:
                continue
            if created < cutoff or count >= MAX_RECORDS or kept + size > self.max_bytes:
                remove.append(path)
            else:
                kept += size
                count += 1
        # An interrupted archive write is never published. Expired staging
        # files have the same lifecycle, without touching a current writer.
        for path in self.entries("tmp"):
            try:
                info = path.stat()
            except FileNotFoundError:
                continue  # Published between listing and stat.
            total += info.st_size
            if info.st_mtime < cutoff:
                remove.append(path)
            else:
                kept += info.st_size
        return remove, {
            "request_debug_bytes": total,
            "request_debug_reclaimable_bytes": total - kept,
            "request_debug_records": len(entries),
            "request_debug_protected_bytes": protected_bytes,
        }

    def cleanup(self, protected=()):
        paths, report = self.plan(protected)
        for path in paths:
            if not path.resolve().is_relative_to(self.root) or path.is_symlink():
                raise ValueError("请求调试记录清理路径无效")
            path.unlink(missing_ok=True)
        return report

    def clear(self, protected: Collection[str] = ()) -> dict[str, int]:
        """Delete every published record except those of running or recoverable work.

        Staging files belong to a writer that may still be active; they keep the
        retention lifecycle of ``plan``.
        """
        removed = kept = 0
        for path, metadata, _ in self._published():
            if self._protected(metadata, protected):
                kept += 1
            else:
                path.unlink(missing_ok=True)
                removed += 1
        return {"removed": removed, "protected": kept}

    def save(self, metadata: dict, request_body: bytes, response_body: bytes | None) -> None:
        identity = uuid.uuid4().hex
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.path(identity)
        temporary = path.with_suffix(".tmp")
        with zipfile.ZipFile(temporary, "x", zipfile.ZIP_STORED) as archive:
            archive.writestr(
                "metadata.json",
                json.dumps(
                    {**metadata, "version": 1, "id": identity, "created": time()},
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            archive.writestr("request.bin", request_body)
            if response_body is not None:
                archive.writestr("response.bin", response_body)
        temporary.replace(path)
