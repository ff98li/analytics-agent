"""Tests for deploy/soc/stack/chain-redact-logs.py (release chain8, cleanup redaction).

The script runs as its own process (isolated with "python -I"; the batch
script calls plain python3) on a logs directory under tmp_path. The secrets
are made-up words.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "deploy" / "soc" / "stack" / "chain-redact-logs.py"
SECRET = "TESTKEY-not-a-secret-chain8-redact-01234"  # 40 characters
SECOND = "TESTKEY-not-a-secret-chain8-redact-second-0123456789"
SHORT = "TESTKEY-not-a-secret-short-0123"  # 31 characters


def run(*args):
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1"},
    )


def write(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.chmod(path, mode)


def test_secret_lengths():
    assert len(SECRET) == 40
    assert len(SHORT) == 31


def test_redacts_logs_keeps_modes_and_links(tmp_path):
    logs = tmp_path / "logs"
    runtime = tmp_path / "run"
    runtime.mkdir()
    outside = tmp_path / "outside.log"
    (runtime / "bearer.token").write_text(SECRET + "\n", encoding="utf-8")
    (runtime / "second.key").write_text(SECOND + "\n", encoding="utf-8")
    (runtime / "short.token").write_text(SHORT + "\n", encoding="utf-8")
    missing = runtime / "missing.token"

    write(logs / "flowmesh.log", ("start\nAuthorization: Bearer %s\nend %s\n" % (SECRET, SECRET)).encode(), 0o640)
    write(logs / "chain" / "pass-b" / "adapter.log", ("key=%s bearer=%s\n" % (SECOND, SECRET)).encode(), 0o600)
    latin = b"caf\xe9 \xff\xfe " + SECRET.encode() + b" \x80\n"
    write(logs / "lumilake.log", latin, 0o644)
    write(logs / "clean.log", ("nothing here, only %s\n" % SHORT).encode(), 0o600)
    outside.write_bytes(("outside %s\n" % SECRET).encode())
    os.symlink(outside, logs / "link.log")
    clean_before = (logs / "clean.log").read_bytes()

    result = run(logs, runtime / "bearer.token", runtime / "second.key", runtime / "short.token", missing)

    assert result.returncode == 0
    assert result.stderr == ""
    assert result.stdout.splitlines() == ["CHAIN8_LOG_REDACTION secrets=2 files_changed=3 unreadable=0"]
    for text in (result.stdout, result.stderr):
        assert SECRET not in text and SECOND not in text and SHORT not in text

    assert (logs / "flowmesh.log").read_bytes() == b"start\nAuthorization: Bearer <redacted>\nend <redacted>\n"
    assert (logs / "chain" / "pass-b" / "adapter.log").read_bytes() == b"key=<redacted> bearer=<redacted>\n"
    assert (logs / "lumilake.log").read_bytes() == b"caf\xe9 \xff\xfe <redacted> \x80\n"
    assert (logs / "clean.log").read_bytes() == clean_before  # a 31-character secret is not used

    assert stat.S_IMODE(os.stat(logs / "flowmesh.log").st_mode) == 0o640
    assert stat.S_IMODE(os.stat(logs / "chain" / "pass-b" / "adapter.log").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(logs / "lumilake.log").st_mode) == 0o644

    assert (logs / "link.log").is_symlink()
    assert os.readlink(logs / "link.log") == str(outside)
    assert outside.read_bytes() == ("outside %s\n" % SECRET).encode()

    leftovers = [p for p in logs.rglob("*") if p.name.endswith(".redact-partial")]
    assert leftovers == []


def test_no_usable_secret_changes_nothing(tmp_path):
    logs = tmp_path / "logs"
    write(logs / "flowmesh.log", ("x %s\n" % SHORT).encode(), 0o600)
    short = tmp_path / "short.token"
    short.write_text(SHORT, encoding="utf-8")
    result = run(logs, short, tmp_path / "missing.token")
    assert result.returncode == 0
    assert result.stdout.splitlines() == ["CHAIN8_LOG_REDACTION secrets=0 files_changed=0 unreadable=0"]
    assert (logs / "flowmesh.log").read_bytes() == ("x %s\n" % SHORT).encode()


def test_unreadable_file_is_counted(tmp_path):
    if os.geteuid() == 0:
        return  # root reads any file
    logs = tmp_path / "logs"
    write(logs / "a.log", ("a %s\n" % SECRET).encode(), 0o600)
    write(logs / "b.log", ("b %s\n" % SECRET).encode(), 0o000)
    secret = tmp_path / "bearer.token"
    secret.write_text(SECRET, encoding="utf-8")
    try:
        result = run(logs, secret)
    finally:
        os.chmod(logs / "b.log", 0o600)
    assert result.returncode == 0
    assert result.stdout.splitlines() == ["CHAIN8_LOG_REDACTION secrets=1 files_changed=1 unreadable=1"]
    assert SECRET not in result.stdout + result.stderr
    assert (logs / "a.log").read_bytes() == b"a <redacted>\n"


def test_bad_arguments_exit_2(tmp_path):
    for args in ((), (tmp_path,), (tmp_path / "no-such-dir", tmp_path / "x.token")):
        result = run(*args)
        assert result.returncode == 2
        assert "CHAIN8_LOG_REDACTION" not in result.stdout
