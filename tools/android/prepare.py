"""Prepare a pinned, entirely local Android wheelhouse and distribution receipts."""

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
import zipfile
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from build_wheels import build, python_version
from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import parse_wheel_filename
from wheelhouse import (
    ANDROID_TAG,
    DEFAULT_CACHE,
    ROOT,
    download,
    normalized,
    sha256,
    verify,
    wheel_info,
    wheel_record_valid,
    write_json,
)

CHAQUOPY_INDEX = "https://chaquo.com/pypi-13.1"
PYPI_INDEX = "https://pypi.org/simple"
ANDROID_COMPATIBILITY = {
    "min_sdk": 28,
    "abi": "arm64-v8a",
    "supported_memory_page_size_bytes": 4096,
    "supports_16k_memory_pages": False,
    "known_4k_load_alignment": [
        "libfreetype",
        "libxml2",
        "libexslt",
        "libxslt",
    ],
    "note": "The locally compiled wheels use 16 KiB alignment; the entire APK does not yet support 16 KiB devices.",
}
SUDACHI_LICENSE_BLOB = "261eeb9e9f8b2b4b0d119366dda99c6fd7d35c64"
SUDACHI_LICENSE_URL = (
    "https://api.github.com/repos/WorksApplications/sudachi.rs/git/blobs/" + SUDACHI_LICENSE_BLOB
)
SUDACHI_LICENSE_SHA256 = "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4"
SOURCE_BUILDS = {"jieba": "0.42.1"}
# Android uses WebView, native inference and its own Office parsers.
DROP = {
    "coloredlogs",
    "flatbuffers",
    "greenlet",
    "humanfriendly",
    "magika",
    "markitdown",
    "mpmath",
    "onnxruntime",
    "pandas",
    "playwright",
    "protobuf",
    "pyee",
    "sympy",
}


def _android_environment() -> dict:
    environment = default_environment()
    environment.update(
        {
            "sys_platform": "android",
            "os_name": "posix",
            "platform_system": "Android",
            "platform_machine": "aarch64",
            "python_version": "3.13",
            "python_full_version": "3.13.7",
        }
    )
    return environment


def _fetch_wheel(cache: Path, filename: str, url: str, digest: str, *, offline: bool) -> None:
    path = cache / "wheels" / filename
    if offline:
        if not path.is_file():
            raise ValueError(f"缺少 {filename}，请运行完整 prepare.py")
        verify(path, digest)
    else:
        download(url, path, digest)


def chaquopy_wheels(cache: Path, *, offline: bool) -> dict:
    """Only the reviewed Android builds may override desktop versions in uv.lock."""
    pins = json.loads(Path(__file__).with_name("chaquopy-wheels.json").read_text("utf-8"))
    records = {}
    for filename, digest in pins.items():
        name, version, _, tags = parse_wheel_filename(filename)
        if (
            name in records
            or Path(filename).name != filename
            or not all(
                tag.platform in {"android_21_arm64_v8a", ANDROID_TAG}
                and (tag.interpreter, tag.abi) in {("cp313", "cp313"), ("py3", "none")}
                for tag in tags
            )
        ):
            raise ValueError(f"Chaquopy wheel 重复或目标不符：{filename}")
        url = f"{CHAQUOPY_INDEX}/{name}/{filename}"
        _fetch_wheel(cache, filename, url, digest, offline=offline)
        records[name] = {
            "name": name,
            "version": str(version),
            "wheel": filename,
            "sha256": digest,
            "source": {"kind": "chaquopy-wheel", "url": url, "sha256": digest},
        }
    return records


def locked_packages() -> dict:
    document = tomllib.loads((ROOT / "uv.lock").read_text("utf-8"))
    return {normalized(item["name"]): item for item in document["package"]}


def source_record(package: dict) -> dict:
    sdist = package["sdist"]
    return {
        "url": sdist["url"],
        "sha256": sdist["hash"].removeprefix("sha256:"),
    }


def sudachi_license(cache: Path, *, offline: bool) -> Path:
    path = cache / "downloads" / "Sudachi-Apache-2.0.txt"
    if not path.exists():
        if offline:
            raise ValueError("缺少已校验的 Sudachi 许可证；先运行完整 prepare.py，或放入指定缓存文件。")
        with urllib.request.urlopen(SUDACHI_LICENSE_URL, timeout=60) as response:
            blob = json.load(response)
        if blob["sha"] != SUDACHI_LICENSE_BLOB or blob["encoding"] != "base64":
            raise ValueError("Sudachi 许可证 Git blob 不匹配")
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_name(path.name + ".part")
        pending.write_bytes(base64.b64decode(blob["content"]))
        verify(pending, SUDACHI_LICENSE_SHA256)
        pending.replace(path)
    verify(path, SUDACHI_LICENSE_SHA256)
    return path


def _license_member(name: str) -> bool:
    return any(
        part.lower().startswith(("license", "licence", "copying", "notice", "ftl.txt"))
        for part in name.split("/")
    )


def _asset_path(root: Path, relative: str) -> Path:
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or "\\" in relative or ":" in relative:
        raise ValueError(f"wheel 内资源路径越界：{relative}")
    return root.joinpath(*path.parts)


def _android_requirements(lines: Iterable[str]) -> Iterator[tuple[str, Requirement]]:
    """Apply the same platform selection to the project and its frozen export."""
    environment = _android_environment()
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        requirement = Requirement(line)
        name = normalized(requirement.name)
        if name in DROP or requirement.marker and not requirement.marker.evaluate(environment):
            continue
        yield name, requirement


def _check_dependencies(records: dict, requires_dist: dict[str, list[str]], project: list[str]) -> None:
    """Check the selected wheels' actual metadata before Gradle installs with --no-deps."""
    environment = _android_environment()
    pending = [(name, "") for name in records]
    # uv export flattens extras. Recover the application's requests first.
    for name, requirement in _android_requirements(project):
        if name not in records:
            raise ValueError(f"Android 清单缺少项目依赖：{requirement}")
        pending.extend((name, normalized(extra)) for extra in requirement.extras)

    # A later wheel may enable an extra on an already visited dependency.
    # Process each (wheel, extra) once, even in a cycle.
    checked = set()
    while pending:
        name, extra = pending.pop()
        if (name, extra) in checked:
            continue
        checked.add((name, extra))
        context = {**environment, "extra": extra}
        for spec in requires_dist[name]:
            requirement = Requirement(spec)
            if requirement.marker and not requirement.marker.evaluate(context):
                continue
            dependency = normalized(requirement.name)
            selected = records.get(dependency)
            if not selected or selected["version"] not in requirement.specifier:
                actual = selected["version"] if selected else "未包含"
                raise ValueError(f"{records[name]['wheel']} 需要 {spec}，Android 清单中为 {actual}")
            pending.extend((dependency, normalized(item)) for item in requirement.extras)


def _write_receipts(cache: Path, records: dict, assets: Path, *, offline: bool) -> dict:
    """Write only the selected wheels' metadata, even when the cache spans several releases."""
    assets.mkdir(parents=True)
    requires_dist = {}
    manifest = {
        "format": 1,
        "uv_lock_sha256": sha256(ROOT / "uv.lock"),
        "android_compatibility": ANDROID_COMPATIBILITY,
        "packages": [],
    }
    for name, record in sorted(records.items()):
        if Path(record["wheel"]).name != record["wheel"]:
            raise ValueError(f"无效的 wheel 文件名：{record['wheel']}")
        path = cache / "wheels" / record["wheel"]
        verify(path, record["sha256"])
        info = wheel_info(path)
        if info["name"] != name or info["version"] != record["version"]:
            raise ValueError(f"wheel 与准备清单不符：{path.name}")
        requires_dist[name] = info["requires_dist"]
        relative = f"{name}-{info['version']}"
        license_files = []
        with zipfile.ZipFile(path) as wheel:
            members = [
                member
                for member in wheel.namelist()
                if not member.endswith("/")
                and (
                    _license_member(member)
                    or member
                    in {
                        info["dist_info"] + "/METADATA",
                        info["dist_info"] + "/WHEEL",
                    }
                )
            ]
            for member in members:
                destination = _asset_path(assets, relative + "/" + member)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(wheel.read(member))
                if _license_member(member):
                    license_files.append(relative + "/" + member)
        manifest["packages"].append(
            {
                "name": name,
                "version": info["version"],
                "wheel": path.name,
                "sha256": record["sha256"],
                "source": record["source"],
                "license_files": license_files,
            }
        )
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    _check_dependencies(records, requires_dist, project["dependencies"])
    license_path = sudachi_license(cache, offline=offline)
    target = assets / f"sudachipy-{records['sudachipy']['version']}" / "LICENSE-Apache-2.0.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(license_path, target)
    sudachi = next(item for item in manifest["packages"] if item["name"] == "sudachipy")
    sudachi["license_files"].append(target.relative_to(assets).as_posix())
    sudachi["supplemental_license"] = {"url": SUDACHI_LICENSE_URL, "sha256": SUDACHI_LICENSE_SHA256}
    for source in sorted((ROOT / "LICENSE").rglob("*")):
        if source.is_file():
            target = assets / "project" / source.relative_to(ROOT / "LICENSE")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    write_json(assets / "manifest.json", manifest)
    (assets / "SHA256SUMS.txt").write_text(
        "".join(f"{item['sha256']}  {item['wheel']}\n" for item in manifest["packages"]), "utf-8"
    )
    (assets / "README.txt").write_text(
        "Terrarium Tavern Android dependency receipts.\n"
        "METADATA and available license files are copied unchanged from the selected wheels.\n"
        "manifest.json records source evidence and any receipts-only verification limits.\n"
        "Native wheels come directly from Chaquopy or from locally compiled, pinned sources.\n"
        "SudachiPy's sdist omits a standalone license; its upstream Apache-2.0 text is included separately.\n"
        "These records describe technical provenance and do not resolve the licensing issues documented by the project.\n",
        "utf-8",
    )
    return manifest


def receipts(cache: Path, records: dict, required: dict, *, offline: bool) -> None:
    if {name: item["version"] for name, item in records.items()} != required:
        raise ValueError("Android wheel 与当前依赖计划不一致")
    # Old caches can contain differently built wheels with the same version. Give
    # Gradle only the verified files and regenerate Python notices as one set.
    assets = cache / "distribution-assets" / "third-party"
    assets.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="receipts-", dir=cache) as work:
        stage = Path(work)
        manifest = _write_receipts(cache, records, stage / "third-party", offline=offline)
        if (assets / "llama.cpp").is_dir():
            shutil.copytree(assets / "llama.cpp", stage / "third-party" / "llama.cpp")
        wheels = stage / "gradle-wheels"
        wheels.mkdir()
        lines = ["--no-index", "--only-binary=:all:", "--require-hashes"]
        for item in manifest["packages"]:
            filename = item["wheel"]
            (wheels / filename).hardlink_to(cache / "wheels" / filename)
            lines.append(f"{item['name']}=={item['version']} --hash=sha256:{item['sha256']}")
        write_json(stage / "wheel-manifest.json", manifest)
        (stage / "requirements.txt").write_text("\n".join(lines) + "\n", "utf-8")
        # Roll back all generated inputs if a running Gradle process holds a file open.
        targets = [assets, cache / "gradle-wheels", cache / "wheel-manifest.json", cache / "requirements.txt"]
        published = []
        try:
            for target in targets:
                old = stage / ("old-" + target.name)
                if target.exists():
                    target.rename(old)
                published.append((target, old))
                (stage / target.name).rename(target)
        except OSError:
            for target, old in reversed(published):
                if target.exists():
                    target.rename(stage / target.name)
                if old.exists():
                    old.rename(target)
            raise
    print(f"已生成 {len(records)} 个 wheel 的本地锁定清单与许可证资产：{assets}", flush=True)


def _pip_environment() -> dict:
    # Honor standard networking environment while excluding user/system pip indexes
    # and find-links. These overrides are confined to this subprocess.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PIP_")}
    env["PIP_CONFIG_FILE"] = os.devnull
    return env


def _pip(arguments: list[str], log: Path) -> None:
    with log.open("w", encoding="utf-8") as stream:
        process = subprocess.run(
            [sys.executable, "-m", "pip", *arguments, "--index-url", PYPI_INDEX, "--timeout", "60"],
            env=_pip_environment(),
            stdout=stream,
            stderr=subprocess.STDOUT,
        )
    if process.returncode:
        raise RuntimeError(f"pip 失败（{process.returncode}）；查看 {log}")


def _requirements_plan(cache: Path, native: dict) -> dict:
    output = cache / "desktop-requirements.txt"
    subprocess.run(
        [
            "uv",
            "export",
            "--frozen",
            "--offline",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--output-file",
            str(output),
        ],
        cwd=ROOT,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    selected = {}
    for name, requirement in _android_requirements(output.read_text("utf-8").splitlines()):
        versions = [item.version for item in requirement.specifier if item.operator == "=="]
        if len(versions) != 1 or len(requirement.specifier) != 1:
            raise ValueError(f"uv 导出项没有精确锁定：{requirement}")
        selected[name] = versions[0]
    selected.update({name: value["version"] for name, value in native.items()})
    (cache / "requirements-plan.txt").write_text(
        "".join(f"{name}=={version}\n" for name, version in sorted(selected.items())), "utf-8"
    )
    return selected


def _source_wheels(cache: Path, lock: dict, *, reuse_existing: bool, offline: bool) -> dict:
    record_path = cache / "source-builds.json"
    previous = json.loads(record_path.read_text("utf-8"))["packages"] if record_path.exists() else {}
    records = {}
    for name, version in SOURCE_BUILDS.items():
        package = lock[name]
        if package["version"] != version:
            raise ValueError(f"{name} 的固定版本已变化，请复核构建方法")
        source = source_record(package)
        path = cache / "wheels" / f"{name}-{version}-py3-none-any.whl"
        prior = previous.get(name)
        if (
            prior
            and prior["version"] == version
            and prior["wheel"] == path.name
            and prior["source"]["sha256"] == source["sha256"]
            and path.is_file()
        ):
            verify(path, prior["sha256"])
            wheel_record_valid(path)
            records[name] = prior
            continue
        if offline:
            raise ValueError(f"缺少匹配的 {name} 源码构建产物或记录，请运行完整 prepare.py")
        if path.exists() and reuse_existing:
            info = wheel_info(path)
            if info["name"] != name or info["version"] != version:
                raise ValueError(f"源码构建 wheel 元数据不匹配：{path.name}")
            wheel_record_valid(path)
            origin = {
                "kind": "existing-source-build",
                **source,
                "verification": "Existing wheel explicitly reused; metadata and RECORD checked, compilation not repeated.",
            }
        else:
            archive_name = Path(urlsplit(source["url"]).path).name
            archive = download(source["url"], cache / "downloads" / archive_name, source["sha256"])
            with tempfile.TemporaryDirectory(prefix="source-wheel-", dir=cache) as stage:
                _pip(
                    ["wheel", "--no-deps", "--no-build-isolation", "--wheel-dir", stage, str(archive)],
                    cache / f"build-{name}.log",
                )
                candidates = list(Path(stage).glob("*.whl"))
                if len(candidates) != 1 or candidates[0].name != path.name:
                    raise ValueError(f"{name} 没有生成预期的纯 Python wheel")
                wheel_record_valid(candidates[0])
                candidates[0].replace(path)
            origin = {"kind": "local-source-build", **source, "build_isolation": False}
        records[name] = {
            "name": name,
            "version": version,
            "wheel": path.name,
            "sha256": sha256(path),
            "source": origin,
        }
    if not offline:
        write_json(record_path, {"format": 1, "packages": records})
    return records


def _pypi_wheels(cache: Path, pending: dict[str, str], lock: dict, *, offline: bool) -> dict:
    """Select the best target wheel from uv.lock, never from a scan of the shared cache."""
    platforms = [ANDROID_TAG]
    tags = [
        *cpython_tags((3, 13), abis=["cp313"], platforms=platforms),
        *compatible_tags((3, 13), interpreter="cp313", platforms=platforms),
    ]
    rank = {tag: index for index, tag in enumerate(tags)}
    records = {}
    for name, version in sorted(pending.items()):
        candidates = []
        for item in lock[name].get("wheels", []):
            filename = Path(urlsplit(item["url"]).path).name
            package, release, _, wheel_tags = parse_wheel_filename(filename)
            matches = wheel_tags & rank.keys()
            if matches and package == name and str(release) == version:
                candidates.append((min(rank[tag] for tag in matches), filename, item))
        if not candidates:
            raise ValueError(f"uv.lock 中没有适合 Android ARM64 的 wheel：{name}=={version}")
        _, filename, item = min(candidates)
        digest = item["hash"].removeprefix("sha256:")
        _fetch_wheel(cache, filename, item["url"], digest, offline=offline)
        records[name] = {
            "name": name,
            "version": version,
            "wheel": filename,
            "sha256": digest,
            "source": {"kind": "pypi-wheel", "url": item["url"], "sha256": digest, "verified_by": "uv.lock"},
        }
    return records


def prepare(cache: Path, *, ndk: Path | None, jobs: int, reuse_existing: bool, offline: bool) -> None:
    python_version()
    cache = cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    lock = locked_packages()
    records = chaquopy_wheels(cache, offline=offline)
    records.update(
        build(cache, ndk=ndk, jobs=jobs, reuse_existing=reuse_existing, offline=offline, lock=lock)
    )
    records.update(_source_wheels(cache, lock, reuse_existing=reuse_existing, offline=offline))
    required = _requirements_plan(cache, records)
    pending = {name: version for name, version in required.items() if name not in records}
    records.update(_pypi_wheels(cache, pending, lock, offline=offline))
    receipts(cache, records, required, offline=offline)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument(
        "--receipts-only", action="store_true", help="仅核对已有 wheel 和生成许可证；不下载或编译"
    )
    parser.add_argument("--ndk", type=Path, help="NDK 27.2.12479018 根目录")
    parser.add_argument("--jobs", type=int, default=4, choices=range(1, 65), metavar="1..64")
    parser.add_argument(
        "--reuse-existing-builds", action="store_true", help="显式复用已另行验证的本地编译 wheel"
    )
    args = parser.parse_args()
    prepare(
        args.cache,
        ndk=args.ndk,
        jobs=args.jobs,
        reuse_existing=args.reuse_existing_builds,
        offline=args.receipts_only,
    )
