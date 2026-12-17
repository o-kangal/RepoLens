import pytest
from fastapi.testclient import TestClient

from repolens.config import Settings
from repolens.main import create_app

LOCAL = "http://localhost"
"""TestClient sends Host: testserver by default, which the API refuses."""


def test_health_returns_ok() -> None:
    client = TestClient(create_app(), base_url=LOCAL)

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize("port", ["", ":8000", ":8080"])
def test_every_default_host_name_is_answered_with_any_port(port: str) -> None:
    client = TestClient(create_app())

    for host in Settings().allowed_hosts:
        response = client.get("/api/health", headers={"Host": host + port})

        assert response.status_code == 200, host


@pytest.mark.parametrize("host", ["example.com", "evil.localhost", "127.0.0.2", "localhost.evil"])
def test_other_host_names_are_refused(host: str) -> None:
    # A page on another site can point its own name at 127.0.0.1 (DNS rebinding); the browser
    # then sends that name as the Host header.
    client = TestClient(create_app())

    response = client.get("/api/health", headers={"Host": host})

    assert response.status_code == 400


def test_allowed_hosts_come_from_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REPOLENS_ALLOWED_HOSTS", "repolens.test, localhost")
    client = TestClient(create_app(Settings()))

    assert client.get("/api/health", headers={"Host": "repolens.test"}).status_code == 200
    assert client.get("/api/health", headers={"Host": "127.0.0.1"}).status_code == 400


def test_cross_site_reads_are_allowed() -> None:
    client = TestClient(create_app(), base_url=LOCAL)

    response = client.get("/api/health", headers={"Sec-Fetch-Site": "cross-site"})

    assert response.status_code == 200
