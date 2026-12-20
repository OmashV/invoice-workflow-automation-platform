import json
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError

from app import db
from app.main import app

client = TestClient(app)


def test_root() -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert response.json() == {
        "name": "Intelligent Invoice Processing & Business Workflow Automation Platform",
        "version": "0.1.0",
    }


def test_liveness_does_not_connect_to_database(monkeypatch) -> None:
    get_engine = MagicMock(side_effect=AssertionError("Unexpected database access"))
    monkeypatch.setattr(db, "get_engine", get_engine)

    response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    get_engine.assert_not_called()


def test_health_runs_postgresql_probe(monkeypatch) -> None:
    engine = MagicMock(spec=Engine)
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    connection = engine.connect.return_value.__enter__.return_value

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    connection.execute.assert_called_once()
    assert str(connection.execute.call_args.args[0]) == "SELECT 1"
    engine.connect.return_value.__exit__.assert_called_once()


def test_health_returns_503_without_leaking_database_errors(monkeypatch, caplog) -> None:
    engine = MagicMock(spec=Engine)
    engine.connect.side_effect = OperationalError(
        None, None, Exception("connection refused with password=sensitive-test-value")
    )
    monkeypatch.setattr(db, "get_engine", lambda: engine)

    response = client.get("/health")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    assert "sensitive-test-value" not in caplog.text
    assert "connection refused" not in caplog.text
    events = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "app.main"
    ]
    assert events == [{"event": "database_health_check_failed", "level": "warning"}]
