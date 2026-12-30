"""Behavioural unit tests for infra/nginx/docker-entrypoint.d/25-tls-and-realip.sh."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
ENTRYPOINT = REPO_ROOT / "infra/nginx/docker-entrypoint.d/25-tls-and-realip.sh"
TLS_TEMPLATE = REPO_ROOT / "infra/nginx/tls.conf.template"

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        not ENTRYPOINT.is_file(),
        reason="Repository root infra/ directory not present",
    ),
]

_STRIPPED_ENV_VARS = (
    "NGINX_CONF_DIR",
    "NGINX_CERT_DIR",
    "NGINX_TLS_TEMPLATE",
    "NGINX_RESOLV_CONF",
    "NGINX_TLS_ENABLED",
    "NGINX_RESOLVER",
    "TRUSTED_PROXY_CIDRS",
    "REAL_IP_HEADER",
    "SERVER_NAME",
)


def _run_entrypoint(
    tmp_path: Path,
    env_overrides: dict[str, str] | None = None,
    *,
    create_default_conf: bool = True,
    certs: tuple[str, ...] = (),
    resolv_conf_content: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    conf_dir = tmp_path / "conf.d"
    cert_dir = tmp_path / "certs"
    conf_dir.mkdir(exist_ok=True)
    cert_dir.mkdir(exist_ok=True)

    if create_default_conf:
        default_conf = conf_dir / "default.conf"
        if not default_conf.exists():
            default_conf.write_text("# http-mode default.conf\n")

    for cert_name in certs:
        (cert_dir / cert_name).write_text("dummy-pem\n")

    resolv_conf = tmp_path / "resolv.conf"
    if resolv_conf_content is not None:
        resolv_conf.write_text(resolv_conf_content)

    env = {k: v for k, v in os.environ.items() if k not in _STRIPPED_ENV_VARS}
    env.update(
        {
            "NGINX_CONF_DIR": str(conf_dir),
            "NGINX_CERT_DIR": str(cert_dir),
            "NGINX_TLS_TEMPLATE": str(TLS_TEMPLATE),
            "NGINX_RESOLV_CONF": str(resolv_conf),
        }
    )
    if env_overrides:
        env.update(env_overrides)

    result = subprocess.run(
        ["sh", str(ENTRYPOINT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, conf_dir, cert_dir


def test_entrypoint_passes_posix_sh_syntax_check():
    check = subprocess.run(["sh", "-n", str(ENTRYPOINT)], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr


def test_tls_auto_without_certs_leaves_http_mode_and_emits_resolver_and_proto_map(tmp_path):
    result, conf_dir, _ = _run_entrypoint(tmp_path, {"NGINX_TLS_ENABLED": "auto"})

    assert result.returncode == 0, result.stderr
    assert (conf_dir / "default.conf").read_text() == "# http-mode default.conf\n"

    realip_conf = (conf_dir / "00-real-ip.conf").read_text()
    assert "resolver 127.0.0.11 valid=10s ipv6=off;" in realip_conf
    assert "resolver_timeout 5s;" in realip_conf
    assert "map $scheme $forwarded_proto {" in realip_conf
    assert "default $scheme;" in realip_conf


def test_tls_auto_with_both_certs_renders_tls_conf_preserving_nginx_vars(tmp_path):
    result, conf_dir, _ = _run_entrypoint(
        tmp_path,
        {
            "NGINX_TLS_ENABLED": "auto",
            "SERVER_NAME": "app.example.com",
        },
        certs=("fullchain.pem", "privkey.pem"),
    )

    assert result.returncode == 0, result.stderr
    default_conf = (conf_dir / "default.conf").read_text()
    assert "listen 443 ssl;" in default_conf
    assert "server_name app.example.com;" in default_conf
    assert "${SERVER_NAME}" not in default_conf
    assert "return 301 https://$host$request_uri;" in default_conf
    assert "ssl_reject_handshake on;" in default_conf
    assert "Strict-Transport-Security" in default_conf


@pytest.mark.parametrize("present_cert", ["fullchain.pem", "privkey.pem"])
def test_tls_auto_with_only_one_cert_warns_and_falls_back_to_http(tmp_path, present_cert):
    result, conf_dir, _ = _run_entrypoint(
        tmp_path,
        {"NGINX_TLS_ENABLED": "auto"},
        certs=(present_cert,),
    )

    assert result.returncode == 0, result.stderr
    assert "WARNING" in result.stderr
    assert "falling back to HTTP" in result.stderr
    assert (conf_dir / "default.conf").read_text() == "# http-mode default.conf\n"


def test_tls_true_without_certs_fails_nonzero_with_clear_error(tmp_path):
    result, conf_dir, _ = _run_entrypoint(tmp_path, {"NGINX_TLS_ENABLED": "true"})

    assert result.returncode != 0
    assert "ERROR" in result.stderr
    assert "NGINX_TLS_ENABLED=true" in result.stderr
    assert (conf_dir / "default.conf").read_text() == "# http-mode default.conf\n"


def test_tls_false_ignores_present_certs(tmp_path):
    result, conf_dir, _ = _run_entrypoint(
        tmp_path,
        {"NGINX_TLS_ENABLED": "false"},
        certs=("fullchain.pem", "privkey.pem"),
    )

    assert result.returncode == 0, result.stderr
    assert (conf_dir / "default.conf").read_text() == "# http-mode default.conf\n"


def test_tls_invalid_value_fails_nonzero(tmp_path):
    result, _, _ = _run_entrypoint(tmp_path, {"NGINX_TLS_ENABLED": "invalid"})

    assert result.returncode != 0
    assert "ERROR" in result.stderr
    assert "NGINX_TLS_ENABLED" in result.stderr


def test_trusted_proxy_cidrs_generates_realip_geo_and_forwarded_proto_map(tmp_path):
    result, conf_dir, _ = _run_entrypoint(
        tmp_path,
        {
            "TRUSTED_PROXY_CIDRS": "10.0.0.0/8,172.16.0.0/12",
            "REAL_IP_HEADER": "CF-Connecting-IP",
        },
    )

    assert result.returncode == 0, result.stderr
    realip_conf = (conf_dir / "00-real-ip.conf").read_text()
    assert "set_real_ip_from 10.0.0.0/8;" in realip_conf
    assert "set_real_ip_from 172.16.0.0/12;" in realip_conf
    assert "real_ip_header CF-Connecting-IP;" in realip_conf
    assert "real_ip_recursive on;" in realip_conf
    assert "geo $realip_remote_addr $trusted_proxy {" in realip_conf
    assert "10.0.0.0/8 1;" in realip_conf
    assert "172.16.0.0/12 1;" in realip_conf
    assert 'map "$trusted_proxy:$http_x_forwarded_proto" $forwarded_proto {' in realip_conf


@pytest.mark.parametrize(
    ("env_var", "bad_value"),
    [
        ("TRUSTED_PROXY_CIDRS", "10.0.0.0/8; evil"),
        ("REAL_IP_HEADER", "X-Forwarded-For; drop"),
        ("NGINX_RESOLVER", "8.8.8.8; evil"),
    ],
)
def test_invalid_network_settings_fail_nonzero(tmp_path, env_var, bad_value):
    result, _, _ = _run_entrypoint(tmp_path, {env_var: bad_value})

    assert result.returncode != 0
    assert "ERROR" in result.stderr
    assert env_var in result.stderr


def test_resolver_auto_reads_nameserver_from_resolv_conf(tmp_path):
    result, conf_dir, _ = _run_entrypoint(
        tmp_path,
        {"NGINX_RESOLVER": "auto"},
        resolv_conf_content="# generated\nsearch svc.cluster.local\nnameserver 10.96.0.10\nnameserver 1.1.1.1\n",
    )

    assert result.returncode == 0, result.stderr
    realip_conf = (conf_dir / "00-real-ip.conf").read_text()
    assert "resolver 10.96.0.10 valid=10s ipv6=off;" in realip_conf


def test_resolver_auto_falls_back_to_docker_dns_when_resolv_conf_absent(tmp_path):
    result, conf_dir, _ = _run_entrypoint(
        tmp_path,
        {"NGINX_RESOLVER": "auto"},
        resolv_conf_content=None,
    )

    assert result.returncode == 0, result.stderr
    realip_conf = (conf_dir / "00-real-ip.conf").read_text()
    assert "resolver 127.0.0.11 valid=10s ipv6=off;" in realip_conf
