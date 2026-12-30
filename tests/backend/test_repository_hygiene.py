"""Publishing must not sweep local secrets or runtime data into source archives."""

from pathlib import Path, PurePosixPath

import pytest

from tools.package_release import publishable


@pytest.mark.parametrize(
    "name",
    [
        "web/.env.production",
        "docs/credentials.json",
        "tests/story.sqlite3-wal",
        "docs/backup.zip",
        "src/tavern/__pycache__/api.pyc",
        "src/tavern/private.key",
        ".agents/skills/example/SKILL.md",
        "src/tavern/static/.agents/notes.json",
        "tools/android/prepare.py",
    ],
)
def test_archive_rejects_private_artifacts(name):
    assert not publishable(PurePosixPath(name))


@pytest.mark.parametrize(
    "name",
    [
        "src/tavern/application/api.py",
        "src/tavern/tokenizer_data/o200k_base.tiktoken.gz",
        "src/tavern/static/web/index.html",
        "web/assets/quote-marks.ttf",
        "vendor/mvu/LICENSE",
        "samples/雾港来信.json",
        "tests/fixtures/retrieval_multilingual.json",
        # Desktop modules import the platform switch.
        "src/tavern/android/platform.py",
    ],
)
def test_archive_keeps_required_sources_and_resources(name):
    assert publishable(PurePosixPath(name))


def test_clean_install_does_not_inherit_live_environment_paths(monkeypatch):
    import os

    from tools.package_portable import build_environment
    from tools.verify_release import installation_environment

    for key in (
        "UV_PROJECT",
        "UV_WORKING_DIR",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PYTHON_INSTALL_DIR",
        "UV_PYTHON",
        "VIRTUAL_ENV",
        "PYTHONHOME",
        "PYTHONPATH",
        "PLAYWRIGHT_NODEJS_PATH",
        "PLAYWRIGHT_BROWSERS_PATH",
        "TAVERN_PLATFORM",
        "TAVERN_DATA",
        "TAVERN_STARTUP_TOKEN",
    ):
        monkeypatch.setenv(key, "existing-user-environment")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    before = dict(os.environ)
    target = Path("isolated-release").resolve()
    env = installation_environment(target)
    for key in ("UV_PROJECT", "UV_WORKING_DIR", "UV_PROJECT_ENVIRONMENT", "UV_PYTHON_INSTALL_DIR"):
        assert Path(env[key]).is_relative_to(target)
    assert Path(env["UV_PROJECT_ENVIRONMENT"]) == target / ".venv"
    assert (
        not {
            "VIRTUAL_ENV",
            "PYTHONHOME",
            "PYTHONPATH",
            "UV_PYTHON",
            "PLAYWRIGHT_NODEJS_PATH",
            "PLAYWRIGHT_BROWSERS_PATH",
        }
        & env.keys()
    )
    assert not any(key.startswith("TAVERN_") for key in env)
    assert env["HTTPS_PROXY"] == before["HTTPS_PROXY"]
    build_env = build_environment()
    assert (
        not {
            "VIRTUAL_ENV",
            "PYTHONHOME",
            "PYTHONPATH",
            "UV_PYTHON",
            "PLAYWRIGHT_NODEJS_PATH",
            "PLAYWRIGHT_BROWSERS_PATH",
        }
        & build_env.keys()
    )
    assert not any(key.startswith(("TAVERN_", "UV_PROJECT", "UV_WORKING_DIR")) for key in build_env)
    assert build_env["HTTPS_PROXY"] == before["HTTPS_PROXY"]
    assert dict(os.environ) == before


def test_runtime_cache_rejects_changed_binary_without_replacing_it(tmp_path):
    import hashlib

    from tools.desktop_runtime import download

    artifact = {
        "url": "https://runtime.invalid/python.zip",
        "sha256": hashlib.sha256(b"verified binary").hexdigest(),
    }
    cached = tmp_path / "python.zip"
    cached.write_bytes(b"changed binary")
    with pytest.raises(ValueError, match="缓存校验失败"):
        download(artifact, tmp_path)
    assert cached.read_bytes() == b"changed binary"


def test_portable_pruning_preserves_runtime_licenses_and_matching_records(tmp_path):
    import base64
    import csv
    import hashlib
    import os

    from tools.portable_resources import prune_resources

    site = tmp_path / "site"
    files = {
        "numpy/__init__.py": b"runtime",
        "numpy/testing/__init__.py": b"public runtime helper",
        "numpy/tests/test_array.py": b"development test",
        "numpy/tests/LICENSE.txt": b"original license",
        "jieba/dict.txt": b"dictionary",
        "jieba/finalseg/prob_emit.py": b"runtime HMM probabilities",
        "jieba/finalseg/prob_emit.p": b"Jython copy",
        "jieba/lac_small/model_baseline/word_emb": b"unused Paddle weights",
        "bin/magika.exe": b"CLI",
        "magika/models/standard_v3_3/model.onnx": b"Python classifier model",
        "google/genai/tests/test_client.py": b"SDK test",
        "google/genai/client.py": b"SDK client",
        "unreviewed_plugin/tests/runtime.py": b"unknown package stays intact",
    }
    rows = []
    for name, data in files.items():
        path = site / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
        rows.append([name, f"sha256={digest}", str(len(data))])
    record = site / "fixture-1.dist-info/RECORD"
    record.parent.mkdir()
    rows.append(["fixture-1.dist-info/RECORD", "", ""])
    with record.open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows(rows)
    cached_record = tmp_path / "upstream-record"
    os.link(record, cached_record)
    original_record = cached_record.read_bytes()

    result = prune_resources(site)
    assert result["files"] == 5
    assert cached_record.read_bytes() == original_record
    with record.open(encoding="utf-8", newline="") as stream:
        retained = list(csv.reader(stream))
    assert {row[0] for row in retained} == {
        path.relative_to(site).as_posix() for path in site.rglob("*") if path.is_file()
    }
    for name in (
        "numpy/__init__.py",
        "numpy/testing/__init__.py",
        "numpy/tests/LICENSE.txt",
        "jieba/dict.txt",
        "jieba/finalseg/prob_emit.py",
        "magika/models/standard_v3_3/model.onnx",
        "google/genai/client.py",
        "unreviewed_plugin/tests/runtime.py",
    ):
        assert (site / name).read_bytes() == files[name]
    assert retained == [row for row in rows if (site / row[0]).is_file()]


def test_portable_pruning_rejects_escaping_record_before_any_deletion(tmp_path):
    from tools.portable_resources import prune_resources

    site = tmp_path / "site"
    record = site / "fixture-1.dist-info/RECORD"
    record.parent.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    candidate = site / "numpy/tests/test_array.py"
    candidate.parent.mkdir(parents=True)
    candidate.write_text("keep until the inventory is checked", encoding="utf-8")
    record.write_text("numpy/tests/test_array.py,,\nnumpy/tests/../../../outside.txt,,\n", encoding="utf-8")
    original = record.read_bytes()
    with pytest.raises(ValueError, match="路径越界"):
        prune_resources(site)
    assert outside.read_text(encoding="utf-8") == "keep"
    assert candidate.is_file() and record.read_bytes() == original


@pytest.fixture
def android_prepare(monkeypatch):
    directory = Path(__file__).resolve().parents[2] / "tools/android"
    if not directory.is_dir():
        pytest.skip("The desktop source archive excludes Android build tools")
    monkeypatch.syspath_prepend(str(directory))
    from tools.android import prepare

    return prepare


def test_android_receipts_require_current_native_build_and_plugin(tmp_path, android_prepare):
    import base64
    import hashlib
    import zipfile

    import build_wheels

    lock = android_prepare.locked_packages()
    version = lock["tiktoken"]["version"]
    path = tmp_path / "wheels" / f"tiktoken-{version}-cp313-cp313-android_24_arm64_v8a.whl"
    path.parent.mkdir()
    # A self-consistent RECORD alone cannot detect a build that omitted tiktoken_ext.
    dist = f"tiktoken-{version}.dist-info"
    metadata = f"Name: tiktoken\nVersion: {version}\n".encode()
    digest = base64.urlsafe_b64encode(hashlib.sha256(metadata).digest()).decode().rstrip("=")
    with zipfile.ZipFile(path, "w") as wheel:
        wheel.writestr(f"{dist}/METADATA", metadata)
        wheel.writestr(
            f"{dist}/RECORD", f"{dist}/METADATA,sha256={digest},{len(metadata)}\n{dist}/RECORD,,\n"
        )
    recipe = Path(build_wheels.__file__)
    recipe_hash = android_prepare.sha256(recipe)
    cargo_hash = android_prepare.sha256(recipe.parent / "native-locks/tiktoken-Cargo.lock")

    def renew(recipe_sha256, rust_lock_sha256):
        record = {
            "version": version,
            "wheel": path.name,
            "sha256": android_prepare.sha256(path),
            "source": android_prepare.source_record(lock["tiktoken"]),
            "recipe_sha256": recipe_sha256,
            "rust_lock_sha256": rust_lock_sha256,
        }
        android_prepare.write_json(tmp_path / "native-builds.json", {"packages": {"tiktoken": record}})
        build_wheels.build(tmp_path, lock=lock, packages=["tiktoken"], offline=True)

    with pytest.raises(ValueError, match="完整 prepare.py"):
        renew("old", cargo_hash)
    with pytest.raises(ValueError, match="完整 prepare.py"):
        renew(recipe_hash, "old")
    with pytest.raises(ValueError, match="tiktoken_ext"):
        renew(recipe_hash, cargo_hash)


def test_android_wheel_extras_propagate_through_cycles(android_prepare):
    project = ["sdk[network]; sys_platform == 'android'", "sdk[desktop]; sys_platform == 'win32'"]
    requires = {
        "sdk": ["google-auth[requests]; extra == 'network'", "unused; extra == 'desktop'"],
        "google-auth": ["requests>=2.30; extra == 'requests'", "sdk[network]; extra == 'requests'"],
        "requests": [],
    }
    records = {name: {"wheel": f"{name}.whl", "version": "1"} for name in requires}
    records["requests"]["version"] = "2.29"
    with pytest.raises(ValueError, match="google-auth.whl.*requests>=2.30"):
        android_prepare._check_dependencies(records, requires, project)
    records["requests"]["version"] = "2.30"
    android_prepare._check_dependencies(records, requires, project)


def test_android_office_dependencies_survive_desktop_pruning(android_prepare):
    import tomllib

    project = tomllib.loads((android_prepare.ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    direct = dict(android_prepare._android_requirements(project["dependencies"]))
    assert "markitdown" not in direct
    assert {"mammoth", "markdownify", "openpyxl"} <= direct.keys()
    assert not direct["uvicorn"].extras
    assert direct["pyjwt"].extras == {"crypto"}
