"""Behavioural unit tests for infra/nginx/docker-entrypoint.d/25-tls-and-realip.sh."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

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


def test_security_headers_shared_via_snippet_and_csp_preserved(tmp_path):
    snippet_path = REPO_ROOT / "infra/nginx/snippets/security-headers.conf"
    assert snippet_path.is_file()
    snippet = snippet_path.read_text()

    shared_headers = (
        'add_header X-Content-Type-Options "nosniff" always;',
        'add_header Referrer-Policy "strict-origin-when-cross-origin" always;',
        'add_header X-Frame-Options "DENY" always;',
        'add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;',
    )
    for header in shared_headers:
        assert header in snippet

    http_conf = (REPO_ROOT / "infra/nginx/templates/default.conf.template").read_text()
    result, conf_dir, _ = _run_entrypoint(
        tmp_path,
        {"NGINX_TLS_ENABLED": "true", "SERVER_NAME": "app.example.com"},
        certs=("fullchain.pem", "privkey.pem"),
    )
    assert result.returncode == 0, result.stderr
    tls_conf = (conf_dir / "default.conf").read_text()

    for rendered in (http_conf, tls_conf):
        assert "include /etc/nginx/snippets/security-headers.conf;" in rendered
        assert "script-src 'self' 'unsafe-inline'" in rendered
        for header in shared_headers:
            assert header not in rendered

    assert "upgrade-insecure-requests" not in http_conf
    assert "upgrade-insecure-requests" in tls_conf
    assert not (REPO_ROOT / "infra/nginx/tls.conf.example").exists()


def test_envsubst_filter_baked_into_dockerfile_not_leaked_to_callers():
    dockerfile = (REPO_ROOT / "infra/nginx/Dockerfile").read_text()
    assert "ENV NGINX_ENVSUBST_FILTER=^SERVER_NAME$" in dockerfile

    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
    nginx_env = compose["services"]["nginx"]["environment"]
    assert "NGINX_ENVSUBST_FILTER" not in nginx_env

    workflow = (REPO_ROOT / ".github/workflows/docker.yml").read_text()
    assert "NGINX_ENVSUBST_FILTER" not in workflow


def test_ci_validates_built_nginx_image_in_all_modes_without_shadow_template():
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/docker.yml").read_text())
    steps = workflow["jobs"]["build"]["steps"]
    nginx_step = next(s for s in steps if "Validate nginx config" in s.get("name", ""))
    run_script = nginx_step["run"]

    assert "nginx:alpine" not in run_script
    assert run_script.count("jobprep-nginx:latest /docker-entrypoint.sh nginx -t") == 3
    assert "NGINX_TLS_ENABLED=false" in run_script
    assert "TRUSTED_PROXY_CIDRS=" in run_script
    assert "NGINX_TLS_ENABLED=true" in run_script
    assert not (REPO_ROOT / "infra/nginx/templates/00-real-ip.conf.template").exists()
