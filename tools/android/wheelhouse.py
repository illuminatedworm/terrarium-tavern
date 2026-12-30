"""Shared downloads and wheel verification for the Android build tools."""

import base64
import csv
import hashlib
import io
import json
import re
import shutil
import urllib.request
import zipfile
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Persistent Android development assets must survive routine .cache cleanup.
DEFAULT_CACHE = ROOT / "android-dev"
ANDROID_TAG = "android_24_arm64_v8a"


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(path: Path, expected: str) -> None:
    if sha256(path) != expected:
        raise ValueError(f"SHA-256 不匹配，保留文件供核对：{path}")


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + ".part")
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", "utf-8")
    pending.replace(path)


def download(url: str, destination: Path, expected: str) -> Path:
    if destination.exists():
        verify(destination, expected)
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    pending = destination.with_name(destination.name + ".part")
    print(f"下载 {destination.name}", flush=True)
    # urllib's default ProxyHandler consumes the caller's standard proxy environment.
    with urllib.request.urlopen(url, timeout=60) as response, pending.open("wb") as output:
        shutil.copyfileobj(response, output)
    verify(pending, expected)
    pending.replace(destination)
    return destination


def wheel_info(path: Path) -> dict:
    with zipfile.ZipFile(path) as archive:
        candidates = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(candidates) != 1:
            raise ValueError(f"wheel 需要唯一 METADATA：{path}")
        metadata = BytesParser().parsebytes(archive.read(candidates[0]))
        return {
            "name": normalized(metadata["Name"]),
            "version": metadata["Version"],
            "dist_info": candidates[0].rsplit("/", 1)[0],
            "requires_dist": metadata.get_all("Requires-Dist", []),
        }


def wheel_record_valid(path: Path) -> None:
    """Check locally built/imported wheels before recording their content hash."""
    info = wheel_info(path)
    record = info["dist_info"] + "/RECORD"
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError(f"wheel 包含重复路径：{path}")
        rows = list(csv.reader(io.StringIO(archive.read(record).decode("utf-8"))))
        if {row[0] for row in rows} != {name for name in names if not name.endswith("/")}:
            raise ValueError(f"wheel RECORD 文件清单不完整：{path}")
        for name, recorded_hash, size in rows:
            if name == record:
                continue
            body = archive.read(name)
            encoded = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b"=").decode()
            if recorded_hash != "sha256=" + encoded or size != str(len(body)):
                raise ValueError(f"wheel RECORD 校验失败：{path.name}: {name}")
