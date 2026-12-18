"""Copies the nightly run's jobs from GitHub into this PC's database.

The workflow force-pushes its jobs.db to a one-commit `jobs-data` branch. A
branch rather than a workflow artifact because git can already sign in to the
private repo, so no extra token is needed. The cloud copy only ever adds to
the local one: pasted ads, scores made here and application statuses stay.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from jobs.config import REPO_ROOT
from jobs.db import get_connection, get_latest_run_time, log_run, migrate

logger = logging.getLogger(__name__)

BRANCH = "jobs-data"
DB_FILE = "jobs.db"
GIT_TIMEOUT_SECONDS = 90

_LOCAL_ONLY = {"status", "status_at"}
_SCORE_COLUMNS = (
    "relevance", "scope", "industry", "role_type", "visa_flag", "reason", "deadline", "scored_at",
)  # fmt: skip


class SyncError(RuntimeError):
    """The message is shown to the user as is."""


@dataclass
class SyncResult:
    new_count: int
    newly_scored_count: int
    cloud_run_at: str | None


def _git(repo: Path, *args: str) -> bytes:
    # Never stop to ask for a password: the web UI has nowhere to type one.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, env=env, timeout=GIT_TIMEOUT_SECONDS, check=False,
        )  # fmt: skip
    except FileNotFoundError as exc:
        raise SyncError("Couldn't sync: git isn't installed or isn't on your PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise SyncError("Couldn't sync: GitHub took too long to answer. Try again.") from exc
    if done.returncode:
        detail = done.stderr.decode("utf-8", "replace").strip()
        logger.warning("sync: git %s failed: %s", args[0], detail)
        if "couldn't find remote ref" in detail:
            raise SyncError(
                "GitHub has no job database yet. It appears after the next nightly run, or "
                "start one now: Actions, Nightly ingest + digest, Run workflow."
            )
        raise SyncError(
            "Couldn't reach GitHub. Check your connection, and that `git fetch` works in "
            "the project folder."
        )
    return done.stdout


def sync_from_github(conn: sqlite3.Connection, repo: Path = REPO_ROOT) -> SyncResult:
    ref = f"refs/remotes/origin/{BRANCH}"
    _git(repo, "fetch", "--quiet", "--depth=1", "origin", f"+refs/heads/{BRANCH}:{ref}")
    data = _git(repo, "show", f"{ref}:{DB_FILE}")
    with tempfile.TemporaryDirectory() as tmp:
        cloud_path = Path(tmp) / DB_FILE
        cloud_path.write_bytes(data)
        result = merge_database(conn, cloud_path)
    log_run(
        conn,
        "sync",
        {"new_count": result.new_count, "cloud_run_at": result.cloud_run_at},
    )
    logger.info("sync: %d new, %d newly scored", result.new_count, result.newly_scored_count)
    return result


def merge_database(conn: sqlite3.Connection, cloud_path: Path) -> SyncResult:
    """Adds the cloud's jobs to `conn`. Modifies the file at `cloud_path`."""
    try:
        with closing(get_connection(cloud_path)) as cloud:
            migrate(cloud)  # it may come from an older version of the code
            cloud_run_at = get_latest_run_time(cloud, "ingest")
    except sqlite3.DatabaseError as exc:
        raise SyncError("The database on GitHub is damaged. Start a fresh nightly run.") from exc

    columns = [
        row["name"]
        for row in conn.execute("PRAGMA table_info(jobs)")
        if row["name"] not in _LOCAL_ONLY
    ]
    names = ", ".join(columns)
    scores = ", ".join(f"{column} = cloud.{column}" for column in _SCORE_COLUMNS)

    conn.execute("ATTACH DATABASE ? AS nightly", (str(cloud_path),))
    try:
        with conn:
            # Existing rows first, so the counts below are about jobs already here.
            newly_scored = conn.execute(
                f"UPDATE jobs SET {scores} FROM nightly.jobs AS cloud"
                " WHERE cloud.job_id = jobs.job_id"
                " AND jobs.scored_at IS NULL AND cloud.scored_at IS NOT NULL"
            ).rowcount
            conn.execute(
                "UPDATE jobs SET"
                " description = COALESCE(NULLIF(jobs.description, ''), cloud.description),"
                " company_url = COALESCE(jobs.company_url, cloud.company_url),"
                " notified_at = COALESCE(jobs.notified_at, cloud.notified_at),"
                " last_seen_at = MAX(jobs.last_seen_at, cloud.last_seen_at)"
                " FROM nightly.jobs AS cloud WHERE cloud.job_id = jobs.job_id"
            )
            new = conn.execute(
                f"INSERT INTO jobs ({names}) SELECT {names} FROM nightly.jobs"
                " WHERE job_id NOT IN (SELECT job_id FROM main.jobs)"
            ).rowcount
    finally:
        conn.execute("DETACH DATABASE nightly")
    return SyncResult(new, newly_scored, cloud_run_at)
