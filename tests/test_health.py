def test_health_without_auth(api_client):
    live = api_client.get("/health/live")
    ready = api_client.get("/health/ready")

    assert live.status_code == 200
    assert live.json() == {"status": "alive"}
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready"}


def test_liveness_does_not_check_database(api_client, api_app, monkeypatch):
    def forbidden_ping():
        raise AssertionError("Liveness must not call the repository")

    monkeypatch.setattr(api_app.state.repository, "ping", forbidden_ping)
    assert api_client.get("/health/live").status_code == 200


def test_sqlite_readiness_with_closed_connection(api_client, api_app):
    api_app.state.repository.close()

    ready = api_client.get("/health/ready")
    assert ready.status_code == 503
    assert ready.json() == {"status": "not_ready"}
    assert api_client.get("/health/live").status_code == 200
