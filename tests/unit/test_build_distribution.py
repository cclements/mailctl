"""The release build's checks on what it ships: the runtime cache and the engine archive."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import build_distribution as distribution  # noqa: E402

sys.path.pop(0)


def _stub_preparation(monkeypatch, calls):
    def extract(archive, destination):
        calls.append("extract")
        root = destination / "python"
        (root / "bin").mkdir(parents=True)
        (root / "lib/python3.13").mkdir(parents=True)
        (root / "bin/python3.13").write_bytes(b"\xcf\xfa\xed\xfe interpreter")
        return root

    monkeypatch.setattr(distribution, "extract_runtime", extract)
    monkeypatch.setattr(distribution, "compile_bytecode", lambda python, tree: None)
    monkeypatch.setattr(distribution, "sign", lambda path, signing, release, **options: None)


def test_a_release_fails_on_a_cached_runtime_that_is_not_the_recorded_one(tmp_path, monkeypatch):
    """The cache is an ignored folder anything on the build Mac can edit."""
    calls = []
    _stub_preparation(monkeypatch, calls)
    pin, signing, archive = {"sha256": "a" * 64}, {"identity": "A"}, tmp_path / "runtime.tar.gz"
    prepared = distribution.prepared_runtime(archive, pin, signing, True, tmp_path)
    recorded = distribution.runtime_id(prepared)
    assert distribution.prepared_runtime(archive, pin, signing, True, tmp_path, recorded) == prepared
    assert calls == ["extract"]

    (prepared / "lib/python3.13/os.py").write_text("planted")
    with pytest.raises(ValueError, match="records " + recorded):
        distribution.prepared_runtime(archive, pin, signing, True, tmp_path, recorded)


def test_a_release_with_no_recorded_id_prepares_python_again(tmp_path, monkeypatch):
    calls = []
    _stub_preparation(monkeypatch, calls)
    pin, signing, archive = {"sha256": "a" * 64}, {"identity": "A"}, tmp_path / "runtime.tar.gz"
    prepared = distribution.prepared_runtime(archive, pin, signing, True, tmp_path)
    (prepared / "lib/python3.13/os.py").write_text("planted in advance")

    again = distribution.prepared_runtime(archive, pin, signing, True, tmp_path)
    assert calls == ["extract", "extract"]
    assert not (again / "lib/python3.13/os.py").exists()


def test_the_runtime_id_recorded_for_releases_is_well_formed():
    config = json.loads((ROOT / "scripts/python-runtime.json").read_text())
    for architecture, identities in config["runtimeIDs"].items():
        assert architecture in config["architectures"]
        assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in identities.values())


def test_the_engine_archive_is_the_same_bytes_for_the_same_files(tmp_path):
    tree = tmp_path / "lib"
    (tree / "mailctl/engine").mkdir(parents=True)
    (tree / "mailctl/__init__.py").write_text("")
    (tree / "mailctl/engine/a.py").write_text("x = 1\n")
    first = distribution.engine_archive(tree)
    os.utime(tree / "mailctl/engine/a.py", (1, 1))
    assert distribution.engine_archive(tree) == first
    assert zipfile.ZipFile(io.BytesIO(first)).namelist() == ["mailctl/__init__.py", "mailctl/engine/a.py"]


def test_the_digest_is_written_into_a_copy_of_the_host_source():
    digest = "0123456789abcdef" * 4
    source = distribution.engine_digest_source(digest)
    assert f'let packagedEngineSHA256 = "{digest}"' in source
    assert distribution.ENGINE_DIGEST_PLACEHOLDER not in source
    with pytest.raises(ValueError):
        distribution.engine_digest_source("not a digest")


def _bootstrap() -> str:
    """The `-c` program the host gives Python, as PythonRunner.swift spells it."""
    swift = (ROOT / "native/Sources/MailCTLCapabilityHost/PythonRunner.swift").read_text()
    return re.search(r'static let bootstrap = #"""\n(.*?)\n"""#', swift, re.S).group(1)


def test_the_host_runs_the_engine_from_the_archive_and_never_from_files_beside_it(tmp_path, mail_env):
    """The engine imports only bytes the host checked, from memory.

    The real package, compiled the way a release compiles it, runs a real
    read against the synthetic store. A `mailctl` folder in the working
    directory, which is where a swap in the app would plant one, is never
    imported.
    """
    library = tmp_path / "lib"
    shutil.copytree(ROOT / "mailctl", library / "mailctl", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    distribution.compile_bytecode(Path(sys.executable), library / "mailctl")
    engine = distribution.engine_archive(library)
    assert any(name.endswith(f".{sys.implementation.cache_tag}.pyc") for name in zipfile.ZipFile(io.BytesIO(engine)).namelist())

    planted = tmp_path / "app" / "mailctl"
    planted.mkdir(parents=True)
    (planted / "__init__.py").write_text("raise SystemExit('planted code ran')\n")
    (planted / "host_runtime.py").write_text("raise SystemExit('planted code ran')\n")

    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", _bootstrap(), "recent", "--json"],
        input=engine, capture_output=True, cwd=planted.parent, check=False,
    )
    assert result.returncode == 0, result.stderr.decode()
    assert b"planted" not in result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "ok" and payload["messages"]

    # Every module in the archive loads from memory, not only those `recent`
    # reaches: one that reads its own file through `__file__` fails here.
    every = _bootstrap().replace(
        "runpy.run_module('mailctl.host_runtime', run_name='__main__')",
        "import importlib\n"
        "for name in sorted(names):\n"
        "    if name.endswith('.py'):\n"
        "        importlib.import_module(name[:-3].replace('/__init__', '').replace('/', '.'))",
    )
    assert every != _bootstrap()
    imported = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", every], input=engine, capture_output=True, check=False)
    assert imported.returncode == 0, imported.stderr.decode()


def test_the_installer_app_carries_the_icon(monkeypatch, tmp_path):
    """Without one, Finder showed a blank placeholder in the disk image."""
    icons = tmp_path / "host"
    icons.mkdir()
    for name in ("Assets.car", "MailCTL.icns"):
        (icons / name).write_text(name)
    monkeypatch.setattr(distribution, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(distribution, "sign", lambda *args, **kwargs: None)
    contents = distribution.build_installer(tmp_path, {}, True, "target", "1.0.0", icons) / "Contents"
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    assert (info["CFBundleIconFile"], info["CFBundleIconName"]) == ("MailCTL", "MailCTL")
    assert sorted(path.name for path in (contents / "Resources").iterdir()) == ["Assets.car", "MailCTL.icns"]
