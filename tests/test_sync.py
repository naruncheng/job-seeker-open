from __future__ import annotations

import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from jobs.config import REPO_ROOT
from jobs.db import get_connection, get_job, log_run, migrate, set_status, upsert_job
from jobs.sync import SyncError, merge_database, sync_from_github


def _add(conn: sqlite3.Connection, job_id: str, **overrides: Any) -> None:
    fields: dict[str, Any] = {
        "job_id": job_id,
        "job_id_full": job_id * 4,
        "source": "adzuna",
        "source_id": "1",
        "title": f"Job {job_id}",
        "company": "Acme",
        "location_raw": "Melbourne",
        "location_city": None,
        "location_country": None,
        "remote": None,
        "url": "https://example.com/1",
        "description": "ad",
        "salary_min": None,
        "salary_max": None,
        "salary_currency": None,
        "posted_at": None,
        "raw_payload": None,
    }
    fields.update(overrides)
    upsert_job(conn, **fields)


def _score(conn: sqlite3.Connection, job_id: str, relevance: int) -> None:
    with conn:
        conn.execute(
            "UPDATE jobs SET relevance = ?, reason = 'why', scored_at = '2026-12-01' "
            "WHERE job_id = ?",
            (relevance, job_id),
        )


@pytest.fixture
def cloud_path(tmp_path: Path) -> Path:
    path = tmp_path / "cloud.db"
    conn = get_connection(path)
    migrate(conn)
    _add(conn, "shared", description="cloud ad")
    _score(conn, "shared", 9)
    _add(conn, "cloudonly", company_url="https://acme.example")
    _score(conn, "cloudonly", 8)
    log_run(conn, "ingest", {"new_count": 2})
    conn.close()
    return path


def test_merge_adds_new_jobs_and_fills_in_scores(
    db_conn: sqlite3.Connection, cloud_path: Path
) -> None:
    _add(db_conn, "shared")

    result = merge_database(db_conn, cloud_path)

    assert (result.new_count, result.newly_scored_count) == (1, 1)
    assert result.cloud_run_at is not None
    new = get_job(db_conn, "cloudonly")
    assert new is not None
    assert (new["relevance"], new["company_url"]) == (8, "https://acme.example")
    assert get_job(db_conn, "shared")["relevance"] == 9  # type: ignore[index]

    again = merge_database(db_conn, cloud_path)
    assert (again.new_count, again.newly_scored_count) == (0, 0)


def test_merge_never_overwrites_local_work(db_conn: sqlite3.Connection, cloud_path: Path) -> None:
    _add(db_conn, "shared", description="the full ad I pasted")
    _score(db_conn, "shared", 4)
    set_status(db_conn, "shared", "applied")
    _add(db_conn, "mine", source="manual")

    merge_database(db_conn, cloud_path)

    job = get_job(db_conn, "shared")
    assert job is not None
    assert job["description"] == "the full ad I pasted"
    assert job["relevance"] == 4
    assert job["status"] == "applied"
    assert get_job(db_conn, "mine") is not None


def test_merge_accepts_a_database_from_before_the_tracking_columns(
    db_conn: sqlite3.Connection, cloud_path: Path
) -> None:
    conn = sqlite3.connect(cloud_path)
    for column in ("company_url", "status", "status_at"):
        conn.execute(f"ALTER TABLE jobs DROP COLUMN {column}")
    conn.execute("DELETE FROM schema_migrations WHERE version = 3")
    conn.commit()
    conn.close()

    assert merge_database(db_conn, cloud_path).new_count == 2


def test_merge_reports_a_damaged_database(db_conn: sqlite3.Connection, tmp_path: Path) -> None:
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database" * 100)
    with pytest.raises(SyncError, match="damaged"):
        merge_database(db_conn, broken)


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def _bash() -> str | None:
    """Git's own bash: plain `bash` on Windows can be the WSL stub."""
    git = shutil.which("git")
    if git:
        for parent in Path(git).parents:
            if (parent / "bin" / "bash.exe").exists():
                return str(parent / "bin" / "bash.exe")
    return shutil.which("bash")


def test_publish_script_then_sync_round_trip(
    db_conn: sqlite3.Connection, cloud_path: Path, tmp_path: Path
) -> None:
    bash = _bash()
    if bash is None:
        pytest.skip("needs bash")
    remote, laptop = tmp_path / "remote.git", tmp_path / "laptop"
    _git("init", "--quiet", "--bare", str(remote))
    _git("init", "--quiet", str(laptop))
    _git("-C", str(laptop), "remote", "add", "origin", remote.as_posix())

    with pytest.raises(SyncError, match="no job database yet"):
        sync_from_github(db_conn, laptop)

    script = REPO_ROOT / ".github" / "publish-db.sh"
    for expected_new in (2, 0):  # publishing twice replaces the commit, not adds one
        subprocess.run(
            [bash, script.as_posix(), cloud_path.as_posix(), remote.as_posix()], check=True
        )
        assert sync_from_github(db_conn, laptop).new_count == expected_new
    assert _git("-C", str(remote), "rev-list", "--count", "jobs-data").strip() == "1"
