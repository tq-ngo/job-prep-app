"""Unit & integration tests for P2.3 (Nginx dynamic DNS, /readyz draining, and compose bootstrap)."""
from pathlib import Path
import subprocess

import pytest
import yaml


@pytest.mark.unit
def test_nginx_dynamic_dns_request_id_and_metrics_block():
    repo_root = Path(__file__).resolve().parents[3]
    if not (repo_root / "infra").is_dir():
        pytest.skip("Repository root infra/ directory not present")

    nginx_conf = (repo_root / "infra/nginx/nginx.conf").read_text()
    realip_tmpl = (repo_root / "infra/nginx/templates/00-real-ip.conf.template").read_text()
    app_conf = (repo_root / "infra/nginx/snippets/app.conf").read_text()
    entrypoint = repo_root / "infra/nginx/docker-entrypoint.d/25-tls-and-realip.sh"
    entrypoint_text = entrypoint.read_text()

    # P2.1 + P2.3 in nginx.conf: JSON logging, request_id map, no static upstreams.
    assert "log_format json_combined escape=json" in nginx_conf
    assert "map $http_x_request_id $req_id" in nginx_conf
    assert "upstream backend" not in nginx_conf
    assert "upstream frontend" not in nginx_conf

    # Fallback template keeps resolver for raw nginx:alpine CI check.
    assert "resolver 127.0.0.11 valid=10s ipv6=off;" in realip_tmpl

    # Entrypoint emits resolver and passes POSIX sh syntax check.
    sh_check = subprocess.run(["sh", "-n", str(entrypoint)], capture_output=True, text=True)
    assert sh_check.returncode == 0, sh_check.stderr
    assert "NGINX_RESOLVER" in entrypoint_text
    assert "resolver %s valid=10s ipv6=off;" in entrypoint_text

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
