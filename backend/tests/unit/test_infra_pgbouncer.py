"""Behavioural unit tests for infra/pgbouncer/entrypoint.sh."""
import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
ENTRYPOINT = REPO_ROOT / "infra/pgbouncer/entrypoint.sh"


def _run_entrypoint(
    conf_dir: Path,
    env_overrides: dict[str, str | None] | None = None,
    args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "POSTGRES_DB": "jobprep",
        "POSTGRES_USER": "jobprep_user",
        "POSTGRES_PASSWORD": "secret-password",
        "PGBOUNCER_CONF_DIR": str(conf_dir),
    }
    if env_overrides:
        for key, value in env_overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    cmd = ["sh", str(ENTRYPOINT)]
    if args is None:
        cmd.append("--render-only")
    else:
        cmd.extend(args)
    return subprocess.run(cmd, env=env, capture_output=True, text=True)


@pytest.mark.unit
def test_render_only_generates_config_and_permissions(tmp_path):
    conf_dir = tmp_path / "pgbouncer"
    result = _run_entrypoint(conf_dir)
    assert result.returncode == 0, result.stderr

    assert conf_dir.is_dir()
    assert stat.S_IMODE(conf_dir.stat().st_mode) == 0o700

    userlist = conf_dir / "userlist.txt"
    assert userlist.is_file()
    assert stat.S_IMODE(userlist.stat().st_mode) == 0o600
    assert userlist.read_text() == '"jobprep_user" "secret-password"\n'

    ini_file = conf_dir / "pgbouncer.ini"
    assert ini_file.is_file()
    ini_text = ini_file.read_text()
    assert "jobprep = host=postgres port=5432 dbname=jobprep" in ini_text
    assert f"unix_socket_dir = {conf_dir}" in ini_text
    assert "auth_type = scram-sha-256" in ini_text
    assert f"auth_file = {userlist}" in ini_text
    assert "pool_mode = transaction" in ini_text
    assert "max_client_conn = 200" in ini_text
    assert "default_pool_size = 25" in ini_text
    assert "reserve_pool_size = 5" in ini_text
    assert (
        "ignore_startup_parameters = "
        "extra_float_digits,options,statement_timeout,idle_in_transaction_session_timeout"
        in ini_text
    )
    assert "admin_users = jobprep_user" in ini_text


@pytest.mark.unit
@pytest.mark.parametrize("missing_var", ["POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"])
def test_missing_required_env_var_fails(tmp_path, missing_var):
    conf_dir = tmp_path / "pgbouncer"
    result = _run_entrypoint(conf_dir, env_overrides={missing_var: None})
    assert result.returncode != 0
    assert missing_var in result.stderr
    assert not (conf_dir / "pgbouncer.ini").exists()


@pytest.mark.unit
def test_double_quotes_in_username_and_password_are_escaped(tmp_path):
    conf_dir = tmp_path / "pgbouncer"
    result = _run_entrypoint(
        conf_dir,
        env_overrides={
            "POSTGRES_USER": 'svc"admin',
            "POSTGRES_PASSWORD": 'p@"ss"word!',
        },
    )
    assert result.returncode == 0, result.stderr
    assert (conf_dir / "userlist.txt").read_text() == '"svc""admin" "p@""ss""word!"\n'


@pytest.mark.unit
@pytest.mark.parametrize("pool_mode", ["session", "transaction", "statement"])
def test_valid_pool_modes_and_custom_limits_render(tmp_path, pool_mode):
    conf_dir = tmp_path / "pgbouncer"
    result = _run_entrypoint(
        conf_dir,
        env_overrides={
            "POSTGRES_HOST": "db.internal.example",
            "POSTGRES_PORT": "5433",
            "PGBOUNCER_POOL_MODE": pool_mode,
            "PGBOUNCER_MAX_CLIENT_CONN": "500",
            "PGBOUNCER_DEFAULT_POOL_SIZE": "40",
            "PGBOUNCER_RESERVE_POOL_SIZE": "0",
        },
    )
    assert result.returncode == 0, result.stderr
    ini_text = (conf_dir / "pgbouncer.ini").read_text()
    assert "jobprep = host=db.internal.example port=5433 dbname=jobprep" in ini_text
    assert f"pool_mode = {pool_mode}" in ini_text
    assert "max_client_conn = 500" in ini_text
    assert "default_pool_size = 40" in ini_text
    assert "reserve_pool_size = 0" in ini_text


@pytest.mark.unit
@pytest.mark.parametrize("bad_mode", ["invalid", "SESSION", "transaction;drop", "trans action"])
def test_invalid_pool_mode_fails_fast(tmp_path, bad_mode):
    conf_dir = tmp_path / "pgbouncer"
    result = _run_entrypoint(conf_dir, env_overrides={"PGBOUNCER_POOL_MODE": bad_mode})
    assert result.returncode != 0
    assert "PGBOUNCER_POOL_MODE" in result.stderr
    assert not (conf_dir / "pgbouncer.ini").exists()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("var_name", "bad_value"),
    [
        ("POSTGRES_PORT", "0"),
        ("POSTGRES_PORT", "-1"),
        ("POSTGRES_PORT", "65536"),
        ("POSTGRES_PORT", "abc"),
        ("POSTGRES_PORT", "5432;foo"),
        ("PGBOUNCER_MAX_CLIENT_CONN", "0"),
        ("PGBOUNCER_MAX_CLIENT_CONN", "-10"),
        ("PGBOUNCER_MAX_CLIENT_CONN", "abc"),
        ("PGBOUNCER_MAX_CLIENT_CONN", "10.5"),
        ("PGBOUNCER_DEFAULT_POOL_SIZE", "0"),
        ("PGBOUNCER_DEFAULT_POOL_SIZE", "-1"),
        ("PGBOUNCER_DEFAULT_POOL_SIZE", "twenty"),
        ("PGBOUNCER_RESERVE_POOL_SIZE", "-1"),
        ("PGBOUNCER_RESERVE_POOL_SIZE", "abc"),
        ("PGBOUNCER_RESERVE_POOL_SIZE", "1.5"),
    ],
)
def test_invalid_numeric_settings_fail_fast(tmp_path, var_name, bad_value):
    conf_dir = tmp_path / "pgbouncer"
    result = _run_entrypoint(conf_dir, env_overrides={var_name: bad_value})
    assert result.returncode != 0
    assert var_name in result.stderr
    assert not (conf_dir / "pgbouncer.ini").exists()


@pytest.mark.unit
@pytest.mark.parametrize("var_name", ["POSTGRES_DB", "POSTGRES_USER", "POSTGRES_HOST"])
@pytest.mark.parametrize(
    "bad_value",
    [
        "bad value",
        "bad\tvalue",
        "bad\nvalue",
        "bad=value",
    ],
)
def test_unsafe_ini_identifiers_fail_fast(tmp_path, var_name, bad_value):
    conf_dir = tmp_path / "pgbouncer"
    result = _run_entrypoint(conf_dir, env_overrides={var_name: bad_value})
    assert result.returncode != 0
    assert var_name in result.stderr
    assert not (conf_dir / "pgbouncer.ini").exists()


@pytest.mark.unit
def test_entrypoint_passes_posix_sh_syntax_check():
    check = subprocess.run(["sh", "-n", str(ENTRYPOINT)], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr


@pytest.mark.unit
def test_entrypoint_execs_pgbouncer_bin_with_rendered_ini(tmp_path):
    conf_dir = tmp_path / "pgbouncer"
    fake_bin = tmp_path / "fake-pgbouncer"
    fake_bin.write_text('#!/bin/sh\nprintf "exec:%s\\n" "$*"\n')
    fake_bin.chmod(0o755)

    result = _run_entrypoint(
        conf_dir,
        env_overrides={"PGBOUNCER_BIN": str(fake_bin)},
        args=[],
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"exec:{conf_dir / 'pgbouncer.ini'}"
