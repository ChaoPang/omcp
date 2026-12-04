"""Tests for SQL Server / Azure SQL MI (mssql / tsql) support."""

from types import SimpleNamespace
import pandas as pd
import pytest

from omcp.db import OmopDatabase, redact_connection_string
from omcp.sql_validator import SQLValidator


class _FakeResult:
    def __init__(self, df: pd.DataFrame):
        self._df = df

    def limit(self, n: int):
        return _FakeResult(self._df.head(n))

    def execute(self) -> pd.DataFrame:
        return self._df


class _FakeIbisConn:
    def __init__(self, df: pd.DataFrame | None = None):
        self.queries: list[str] = []
        self._df = df if df is not None else pd.DataFrame({"ok": [1]})

    def sql(self, query: str):
        self.queries.append(query)
        return _FakeResult(self._df)

    def disconnect(self):
        pass


def test_mssql_connection_string_maps_to_tsql_dialect_and_connects(monkeypatch):
    captured = {}
    fake_conn = _FakeIbisConn()

    def fake_mssql_connect(**kwargs):
        captured.update(kwargs)
        return fake_conn

    monkeypatch.setattr("omcp.db.ibis", SimpleNamespace(mssql=SimpleNamespace(connect=fake_mssql_connect)))

    dsn = (
        "mssql://reader:p%40ss%3A1@my-mi.database.windows.net:1433/omop_cdm"
        "?driver=ODBC+Driver+18+for+SQL+Server&Encrypt=yes&TrustServerCertificate=no"
    )
    db = OmopDatabase(dsn, cdm_schema="dbo", vocab_schema="dbo")

    assert db.target_dialect == "tsql"
    assert db.get_sql_dialect() == {"dialect": "tsql"}
    assert db.sql_validator.dialect == "tsql"
    assert captured == {
        "host": "my-mi.database.windows.net",
        "port": 1433,
        "user": "reader",
        "password": "p@ss:1",
        "database": "omop_cdm",
        "driver": "ODBC Driver 18 for SQL Server",
        "Encrypt": "yes",
        "TrustServerCertificate": "no",
    }
    # Health check uses a named column alias (required by SQL Server subqueries).
    assert fake_conn.queries == ["SELECT 1 AS ok"]


def test_tsql_validator_accepts_tsql_and_rejects_non_select():
    validator = SQLValidator(dialect="tsql")
    assert validator.validate_sql(
        "SELECT TOP 10 person_id, year_of_birth FROM [dbo].[person] ORDER BY person_id"
    ) == []
    assert validator.validate_sql(
        "SELECT COUNT(*) AS n FROM dbo.visit_occurrence WHERE visit_start_date >= DATEADD(day, -30, GETDATE())"
    ) == []
    assert validator.validate_sql("DELETE FROM dbo.person") != []
    assert validator.validate_sql("SELECT * FROM dbo.not_an_omop_table") != []


def test_read_query_and_info_schema_strip_trailing_semicolon_for_subqueries(monkeypatch):
    fake_conn = _FakeIbisConn(pd.DataFrame({"person_id": [101]}))
    monkeypatch.setattr("omcp.db.ibis", SimpleNamespace(mssql=SimpleNamespace(connect=lambda **kw: fake_conn)))

    db = OmopDatabase("mssql://u:p@host:1433/db?driver=ODBC+Driver+18+for+SQL+Server", cdm_schema="dbo", vocab_schema="dbo")
    fake_conn.queries.clear()

    db.get_information_schema()
    assert not fake_conn.queries[-1].strip().endswith(";")

    db.read_query("SELECT TOP 5 person_id FROM dbo.person;")
    assert not fake_conn.queries[-1].strip().endswith(";")


def test_redact_connection_string_hides_password():
    redacted = redact_connection_string("mssql://reader:supersecret@host:1433/omop?Encrypt=yes")
    assert "supersecret" not in redacted
    assert "reader:***@" in redacted
    assert "host:1433/omop" in redacted


def test_lookup_query_builder_supports_tsql_and_postgres():
    from omcp.db import build_concept_lookup_query

    tsql = build_concept_lookup_query("dbo", "Drug", "RxNorm", "aspirin", 10, dialect="tsql")
    assert "SELECT TOP 10" in tsql
    assert "LEN(concept_name)" in tsql
    assert "LIMIT" not in tsql
    assert SQLValidator(dialect="tsql").validate_sql(tsql) == []

    # Single quotes in term are escaped safely.
    tsql_quoted = build_concept_lookup_query("dbo", "Condition", "SNOMED", "Crohn's", 5, dialect="tsql")
    assert "Crohn''s" in tsql_quoted
    assert SQLValidator(dialect="tsql").validate_sql(tsql_quoted) == []

    pg = build_concept_lookup_query("cdm", "Condition", "SNOMED", "diabetes", 10, dialect="postgres")
    assert "LENGTH(concept_name)" in pg
    assert "LIMIT 10" in pg
    assert SQLValidator(dialect="postgres").validate_sql(pg) == []
