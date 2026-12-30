"""Unit & integration tests for P2.3 (Nginx dynamic DNS, /readyz draining, and compose bootstrap)."""
import os
import subprocess
from pathlib import Path

import pytest
import yaml


@pytest.mark.unit
def test_nginx_dynamic_dns_request_id_and_metrics_block(tmp_path):
    repo_root = Path(__file__).resolve().parents[3]
    if not (repo_root / "infra").is_dir():
        pytest.skip("Repository root infra/ directory not present")

    nginx_conf = (repo_root / "infra/nginx/nginx.conf").read_text()
    entrypoint = repo_root / "infra/nginx/docker-entrypoint.d/25-tls-and-realip.sh"
    app_conf = (repo_root / "infra/nginx/snippets/app.conf").read_text()

    # P2.1 + P2.3 in nginx.conf: JSON logging, request_id map, no static upstreams.
    assert "log_format json_combined escape=json" in nginx_conf
    assert "map $http_x_request_id $req_id" in nginx_conf
    assert "upstream backend" not in nginx_conf
    assert "upstream frontend" not in nginx_conf

    # Entrypoint emits the default Docker DNS resolver into 00-real-ip.conf.
    conf_dir = tmp_path / "conf.d"
    cert_dir = tmp_path / "certs"
    conf_dir.mkdir()
    cert_dir.mkdir()
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("NGINX_RESOLVER", "NGINX_TLS_ENABLED", "TRUSTED_PROXY_CIDRS")
    }
    env.update(
        {
            "NGINX_CONF_DIR": str(conf_dir),
            "NGINX_CERT_DIR": str(cert_dir),
            "NGINX_TLS_ENABLED": "false",
        }
    )
    result = subprocess.run(["sh", str(entrypoint)], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "resolver 127.0.0.11 valid=10s ipv6=off;" in (conf_dir / "00-real-ip.conf").read_text()

    # app.conf uses dynamic variables for proxy_pass, passes X-Request-ID, blocks /metrics.
    assert "set $backend_upstream http://backend:8000;" in app_conf
    assert "set $frontend_upstream http://frontend:3000;" in app_conf
    assert "proxy_pass $backend_upstream;" in app_conf
    assert "proxy_pass $frontend_upstream;" in app_conf
    assert "proxy_pass http://backend" not in app_conf
    assert "proxy_pass http://frontend" not in app_conf
    assert "proxy_set_header X-Request-ID $req_id;" in app_conf
    assert "location ~ ^/(docs|redoc|openapi\\.json|metrics)$" in app_conf
    assert "location = /readyz" in app_conf


@pytest.mark.unit
def test_compose_files_valid_yaml_and_wire_bootstrap_and_resolver():
    repo_root = Path(__file__).resolve().parents[3]
    compose_path = repo_root / "docker-compose.yml"
    ha_path = repo_root / "docker-compose.ha.yml"
    if not compose_path.is_file():
        pytest.skip("docker-compose.yml not present")

    compose_data = yaml.safe_load(compose_path.read_text())
    services = compose_data["services"]

    assert "bootstrap" in services
    assert services["bootstrap"]["command"] == ["python", "-m", "app.tasks.bootstrap"]
    assert services["bootstrap"]["restart"] == "no"
    assert "NGINX_RESOLVER" in services["nginx"]["environment"]
    assert "LOG_FORMAT" in services["backend"]["environment"]

    # docker-compose.ha.yml includes !reset tag so check text + bootstrap presence.
    ha_text = ha_path.read_text()
    assert "bootstrap:" in ha_text


@pytest.mark.integration
async def test_readyz_returns_503_while_draining(client):
    from app.main import app

    ok = await client.get("/readyz")
    assert ok.status_code == 200
    assert ok.json() == {"status": "ready"}

    app.state.draining = True
    try:
        draining = await client.get("/readyz")
        assert draining.status_code == 503
        assert draining.json() == {"status": "draining"}
    finally:
        app.state.draining = False
