"""Fixture-root override: point agentdatum at another contract's parquet files.

A deployment swaps the semantic contract through AGENTDATUM_MANIFEST; the
physical rows must be swappable the same way. Both the db.py connector and
the env.py read-only environment resolve the same AGENTDATUM_FIXTURES variable,
so compile-time checks and execution see identical tables.
"""

from __future__ import annotations

from pathlib import Path

from agentdatum.db import DEFAULT_FIXTURES, connect, resolved_fixtures
from agentdatum.env import ExecutionEnvironment
from agentdatum.env import resolved_fixtures as env_resolved_fixtures

SOUTHWIND = Path(__file__).resolve().parents[1] / "fixtures" / "southwind"
DEFAULT_NAMES = {p.stem for p in SOUTHWIND.glob("*.parquet")}


def test_explicit_directory_wins(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENTDATUM_FIXTURES", str(tmp_path / "env"))
    assert resolved_fixtures(tmp_path / "arg") == tmp_path / "arg"
    assert env_resolved_fixtures(tmp_path / "arg") == tmp_path / "arg"


def test_environment_variable_selects_fixture_root(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENTDATUM_FIXTURES", str(tmp_path))
    assert resolved_fixtures() == tmp_path
    assert env_resolved_fixtures() == tmp_path


def test_default_root_when_no_override(monkeypatch) -> None:
    monkeypatch.delenv("AGENTDATUM_FIXTURES", raising=False)
    assert resolved_fixtures() == DEFAULT_FIXTURES == env_resolved_fixtures()


def test_connector_reads_from_overridden_root(monkeypatch, tmp_path: Path) -> None:
    """One parquet in the override root is enough to build a view there."""

    source = next(iter(DEFAULT_NAMES))
    origin = SOUTHWIND / f"{source}.parquet"
    (tmp_path / f"{source}.parquet").write_bytes(origin.read_bytes())
    monkeypatch.setenv("AGENTDATUM_FIXTURES", str(tmp_path))
    con = connect(table_references=[source])
    try:
        rows = con.execute(f'SELECT count(*) FROM "{source}"').fetchone()[0]
        assert rows > 0
    finally:
        con.close()


def test_env_materializes_from_overridden_root(monkeypatch, tmp_path: Path) -> None:
    source = next(iter(DEFAULT_NAMES))
    origin = SOUTHWIND / f"{source}.parquet"
    (tmp_path / f"{source}.parquet").write_bytes(origin.read_bytes())
    monkeypatch.setenv("AGENTDATUM_FIXTURES", str(tmp_path))
    with ExecutionEnvironment() as env:
        rows = env.connection.execute(f'SELECT count(*) FROM "{source}"').fetchone()[0]
        assert rows > 0
