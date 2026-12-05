"""Pytest configuration and fixtures for Net Sentinel tests."""

import pytest
import sqlite3
from app.database import init_db_conn
from app.main import app


@pytest.fixture(scope="session", autouse=True)
def initialize_database():
    """Initialize database schema before test session starts."""
    # Ensure the database file exists and schema is created
    from app.database import get_db_connection, init_db
    init_db()
    yield
    # Cleanup not needed for SQLite file-based DB


@pytest.fixture(scope="function")
def fresh_db(tmp_path):
    """Create a fresh database for isolated tests."""
    test_db = tmp_path / "test.db"
    conn = sqlite3.connect(test_db)
    conn.row_factory = sqlite3.Row
    init_db_conn(conn)
    yield conn
    conn.close()


@pytest.fixture(scope="function")
def client_with_lifespan():
    """TestClient that properly handles FastAPI lifespan events."""
    from fastapi.testclient import TestClient
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client