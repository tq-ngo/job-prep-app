"""Behavioural tests for infra/postgres/backup.sh and infra/postgres/restore.sh."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
POSTGRES_DIR = REPO_ROOT / "infra" / "postgres"
COMMON_SH = POSTGRES_DIR / "common.sh"
BACKUP_SH = POSTGRES_DIR / "backup.sh"
RESTORE_SH = POSTGRES_DIR / "restore.sh"

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        not (COMMON_SH.is_file() and BACKUP_SH.is_file() and RESTORE_SH.is_file()),
        reason="infra/postgres scripts not present",
    ),
]


def _make_fake_pg_exec(tmp_path: Path) -> tuple[Path, Path]:
    """Create an executable fake PG_EXEC script and its invocation log file."""
    log_file = tmp_path / "pg_exec.log"
    script = tmp_path / "fake_pg_exec.sh"
    script.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
echo "$*" >> "${FAKE_PG_LOG}"
cmd="$1"
shift
if [[ "${cmd}" == "pg_dump" ]]; then
  printf 'PGDMP-FAKE-ARCHIVE-DATA\\n'
  exit 0
fi
if [[ "${cmd}" == "pg_restore" ]]; then
  # Drain stdin so upstream writers do not get SIGPIPE
  body="$(cat)"
  if [[ "${1:-}" == "--list" ]]; then
    if [[ "${FAKE_PG_FAIL_LIST:-0}" == "1" ]]; then
      echo "pg_restore: error: input file does not appear to be a valid archive" >&2
      exit 1
    fi
    printf 'TABLE DATA public jobs\\n'
    exit 0
  fi
  if [[ -z "${body}" ]]; then
    echo "pg_restore: error: empty archive" >&2
    exit 1
  fi
  exit 0
fi
echo "unexpected command: ${cmd}" >&2
exit 2
"""
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, log_file


def _base_env(tmp_path: Path, fake_pg: Path, log_file: Path, backup_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "ROOT_DIR": str(tmp_path),
            "BACKUP_DIR": str(backup_dir),
            "POSTGRES_USER": "testuser",
            "POSTGRES_DB": "testdb",
            "PG_EXEC": str(fake_pg),
            "FAKE_PG_LOG": str(log_file),
        }
    )
    return env


@pytest.fixture
def created_backup(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    """Run backup.sh with a fake PG_EXEC, clear the log, and return (dump_file, log_file, env)."""
    backup_dir = tmp_path / "backups"
    fake_pg, log_file = _make_fake_pg_exec(tmp_path)
    env = _base_env(tmp_path, fake_pg, log_file, backup_dir)

    backup_res = subprocess.run(
        ["bash", str(BACKUP_SH)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert backup_res.returncode == 0, backup_res.stderr

    dump_file = next(backup_dir.glob("*.dump"))
    log_file.write_text("")
    return dump_file, log_file, env


def test_backup_creates_dump_and_relative_checksum_without_leftover_tmp(tmp_path: Path):
    backup_dir = tmp_path / "backups"
    fake_pg, log_file = _make_fake_pg_exec(tmp_path)
    env = _base_env(tmp_path, fake_pg, log_file, backup_dir)

    result = subprocess.run(
        ["bash", str(BACKUP_SH)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"

    dumps = list(backup_dir.glob("*.dump"))
    checksums = list(backup_dir.glob("*.dump.sha256"))
    tmps = list(backup_dir.glob("*.tmp"))

    assert len(dumps) == 1
    assert len(checksums) == 1
    assert tmps == []

    dump_file = dumps[0]
    checksum_line = checksums[0].read_text().strip()
    digest, filename = checksum_line.split(None, 1)

    expected_digest = hashlib.sha256(dump_file.read_bytes()).hexdigest()
    assert digest == expected_digest
    assert filename == dump_file.name
    assert "/" not in filename


def test_backup_aborts_without_promoting_when_list_verification_fails(tmp_path: Path):
    backup_dir = tmp_path / "backups"
    fake_pg, log_file = _make_fake_pg_exec(tmp_path)
    env = _base_env(tmp_path, fake_pg, log_file, backup_dir)
    env["FAKE_PG_FAIL_LIST"] = "1"

    result = subprocess.run(
        ["bash", str(BACKUP_SH)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert list(backup_dir.glob("*.dump")) == []
    assert list(backup_dir.glob("*.dump.sha256")) == []
    assert list(backup_dir.glob("*.tmp")) == []


def test_backup_prunes_old_files_beyond_retention_days_and_keeps_fresh(tmp_path: Path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True)

    old_dump = backup_dir / "testdb_20200101T000000Z.dump"
    old_sha = backup_dir / "testdb_20200101T000000Z.dump.sha256"
    fresh_dump = backup_dir / "testdb_20261229T000000Z.dump"
    fresh_sha = backup_dir / "testdb_20261229T000000Z.dump.sha256"

    for f in (old_dump, old_sha, fresh_dump, fresh_sha):
        f.write_text("placeholder\n")

    # Set mtime of old files to 10 days ago, with BACKUP_RETENTION_DAYS=3
    ten_days_ago = time.time() - (10 * 86400)
    os.utime(old_dump, (ten_days_ago, ten_days_ago))
    os.utime(old_sha, (ten_days_ago, ten_days_ago))

    fake_pg, log_file = _make_fake_pg_exec(tmp_path)
    env = _base_env(tmp_path, fake_pg, log_file, backup_dir)
    env["BACKUP_RETENTION_DAYS"] = "3"

    result = subprocess.run(
        ["bash", str(BACKUP_SH)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"

    assert not old_dump.exists()
    assert not old_sha.exists()
    assert fresh_dump.exists()
    assert fresh_sha.exists()


def test_restore_verifies_moved_backup_pair_in_different_directory(
    tmp_path: Path,
    created_backup: tuple[Path, Path, dict[str, str]],
):
    orig_dump, _, env = created_backup
    orig_sha = orig_dump.parent / f"{orig_dump.name}.sha256"

    moved_dir = tmp_path / "archive-moved"
    moved_dir.mkdir()
    moved_dump = moved_dir / orig_dump.name
    moved_sha = moved_dir / orig_sha.name
    shutil.move(str(orig_dump), str(moved_dump))
    shutil.move(str(orig_sha), str(moved_sha))

    restore_res = subprocess.run(
        ["bash", str(RESTORE_SH), str(moved_dump)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert restore_res.returncode == 0, f"stdout={restore_res.stdout}\nstderr={restore_res.stderr}"
    assert "Verified archive" in restore_res.stdout


def test_restore_fails_on_tampered_checksum(
    created_backup: tuple[Path, Path, dict[str, str]],
):
    dump_file, log_file, env = created_backup
    # Tamper with the dump contents after checksum generation
    dump_file.write_bytes(dump_file.read_bytes() + b"CORRUPTED")

    restore_res = subprocess.run(
        ["bash", str(RESTORE_SH), str(dump_file), "--yes"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert restore_res.returncode != 0
    # Must fail before invoking pg_restore
    assert log_file.read_text().strip() == ""


def test_restore_without_yes_verifies_only_and_skips_restore_execution(
    created_backup: tuple[Path, Path, dict[str, str]],
):
    dump_file, log_file, env = created_backup

    restore_res = subprocess.run(
        ["bash", str(RESTORE_SH), str(dump_file)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert restore_res.returncode == 0, f"stdout={restore_res.stdout}\nstderr={restore_res.stderr}"

    invocations = [line for line in log_file.read_text().splitlines() if line.strip()]
    assert invocations == ["pg_restore --list"]


def test_restore_with_yes_invokes_pg_restore_with_expected_flags(
    created_backup: tuple[Path, Path, dict[str, str]],
):
    dump_file, log_file, env = created_backup

    restore_res = subprocess.run(
        ["bash", str(RESTORE_SH), str(dump_file), "--yes"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert restore_res.returncode == 0, f"stdout={restore_res.stdout}\nstderr={restore_res.stderr}"

    invocations = [line for line in log_file.read_text().splitlines() if line.strip()]
    assert len(invocations) == 2
    assert invocations[0] == "pg_restore --list"
    assert invocations[1] == (
        "pg_restore -U testuser -d testdb "
        "--clean --if-exists --no-owner --no-privileges --single-transaction"
    )


def test_postgres_scripts_pass_bash_syntax_check():
    for script in (COMMON_SH, BACKUP_SH, RESTORE_SH):
        check = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert check.returncode == 0, f"{script.name}: {check.stderr}"


