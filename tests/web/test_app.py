from __future__ import annotations

import re
import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from flask.testing import FlaskClient

from jobs.db import get_connection, get_job, log_run, upsert_job
from jobs.letters import generate
from jobs.letters.generate import LetterResult
from jobs.sync import SyncError, SyncResult
from jobs.web import app as app_module
from jobs.web.app import ad_html, closing_text, create_app, found_since
from jobs.web.tasks import TaskRunner

JOB_ID = "0123456789abcdef"


def _insert(conn: sqlite3.Connection, job_id: str = JOB_ID, **overrides: Any) -> None:
    fields: dict[str, Any] = {
        "job_id": job_id,
        "job_id_full": job_id * 4,
        "source": "adzuna",
        "source_id": "1",
        "title": "Graduate Robotics Engineer",
        "company": "Acme Robotics",
        "location_raw": "Melbourne VIC",
        "location_city": None,
        "location_country": None,
        "remote": None,
        "url": "https://example.com/job/1",
        "description": "Build robots. Requires a mechatronics degree.",
        "salary_min": None,
        "salary_max": None,
        "salary_currency": None,
        "posted_at": None,
        "raw_payload": None,
    }
    fields.update(overrides)
    upsert_job(conn, **fields)


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path]:
    letters = tmp_path / "letters"
    letters.mkdir()
    return tmp_path / "jobs.db", letters


@pytest.fixture
def client(paths: tuple[Path, Path]) -> FlaskClient:
    db_path, letters = paths
    app = create_app(db_path=db_path, letters_dir=letters, background=False)
    conn = get_connection(db_path)
    _insert(conn)
    _insert(
        conn,
        job_id="fedcba9876543210",
        title="Sales Manager",
        company="Other Co",
        source="jobspy:linkedin",
    )
    conn.close()
    return app.test_client()


def test_list_shows_jobs_and_filters_by_search(client: FlaskClient) -> None:
    page = client.get("/?view=all").get_data(as_text=True)
    assert "Graduate Robotics Engineer" in page
    assert "Sales Manager" in page

    page = client.get("/?q=robot").get_data(as_text=True)
    assert "Graduate Robotics Engineer" in page
    assert "Sales Manager" not in page


def test_list_filters_by_source(client: FlaskClient) -> None:
    page = client.get("/?view=all&source=jobspy").get_data(as_text=True)
    assert "Sales Manager" in page
    assert "Graduate Robotics Engineer" not in page


def test_job_detail_and_unknown_or_malformed_ids_404(client: FlaskClient) -> None:
    page = client.get(f"/job/{JOB_ID}").get_data(as_text=True)
    assert "Acme Robotics" in page
    assert "Write cover letter" in page
    assert client.get("/job/ffffffffffffffff").status_code == 404
    assert client.get("/job/..%2F..%2Fetc").status_code == 404


def test_add_with_pasted_text_saves_and_redirects(
    client: FlaskClient, paths: tuple[Path, Path]
) -> None:
    resp = client.post(
        "/add",
        data={
            "title": "Graduate Mechatronics Engineer",
            "company": "SRLA",
            "url": "https://www.linkedin.com/jobs/view/123",
            "location": "Melbourne",
            "description": "Full pasted ad text.",
        },
    )
    assert resp.status_code == 302
    job_id = resp.headers["Location"].rsplit("/", 1)[-1].split("?")[0]
    conn = get_connection(paths[0])
    job = get_job(conn, job_id)
    conn.close()
    assert job is not None
    assert job["source"] == "manual"
    assert job["description"] == "Full pasted ad text."
    assert job["status"] == "shortlisted"


def test_add_without_text_falls_back_to_paste_prompt_when_fetch_fails(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "fetch_job_description", lambda url: (None, 0.0))
    resp = client.post(
        "/add",
        data={"title": "T", "company": "C", "url": "https://www.linkedin.com/jobs/view/1"},
    )
    page = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "Paste the ad text" in page
    assert 'value="C"' in page  # form keeps what was typed


def test_add_rejects_non_http_links(client: FlaskClient) -> None:
    resp = client.post(
        "/add",
        data={"title": "T", "company": "C", "url": "javascript:alert(1)", "description": "x"},
    )
    assert resp.status_code == 200
    assert "should start with http" in resp.get_data(as_text=True)


def test_letter_saves_pasted_ad_then_generates(
    client: FlaskClient, paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path, letters = paths
    seen: dict[str, Any] = {}

    def fake_run_letter(conn: sqlite3.Connection, job_id: str) -> LetterResult:
        seen["description"] = get_job(conn, job_id)["description"]  # type: ignore[index]
        md = letters / f"{job_id}.md"
        md.write_text("# Title — Co\n\nTo the hiring manager,\n\nSecond para.\n", encoding="utf-8")
        return LetterResult(
            generated=True,
            markdown_path=md,
            spend_usd=0.04,
            terms_used=["CAD", "robotics"],
            terms_missed=["ROS"],
        )

    monkeypatch.setattr(generate, "run_letter", fake_run_letter)
    resp = client.post(f"/job/{JOB_ID}/letter", data={"description": "The full ad."})
    assert resp.status_code == 302
    assert seen["description"] == "The full ad."

    page = client.get(f"/job/{JOB_ID}").get_data(as_text=True)
    assert "To the hiring manager," in page
    assert "Title — Co" not in page  # heading line stripped from the letter body
    assert "2/3 requirements you meet" in page
    assert "Download .docx" in page

    download = client.get(f"/job/{JOB_ID}/letter.docx")
    assert download.status_code == 200
    assert download.data[:2] == b"PK"  # a real .docx (zip), built from the saved letter
    expected = f"Cover Letter Acme Robotics {date.today().year}.docx"
    assert expected in download.headers["Content-Disposition"]
    assert client.get(f"/job/{JOB_ID}/letter.exe").status_code == 404


def test_letter_failure_is_shown_not_raised(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        generate,
        "run_letter",
        lambda conn, job_id: LetterResult(skipped_reason="missing ANTHROPIC_API_KEY"),
    )
    resp = client.post(f"/job/{JOB_ID}/letter", follow_redirects=True)
    assert "missing ANTHROPIC_API_KEY" in resp.get_data(as_text=True)


def test_truncated_ad_warns(paths: tuple[Path, Path]) -> None:
    db_path, letters = paths
    app = create_app(db_path=db_path, letters_dir=letters, background=False)
    conn = get_connection(db_path)
    _insert(conn, description="Short teaser of the ad...")
    conn.close()
    page = app.test_client().get(f"/job/{JOB_ID}").get_data(as_text=True)
    assert "Only the start of this ad was saved" in page


def test_cross_origin_post_is_refused(client: FlaskClient) -> None:
    resp = client.post(f"/job/{JOB_ID}/letter", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403


def test_untrusted_host_is_refused(client: FlaskClient) -> None:
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 400


def test_ingest_button_reports_counts(client: FlaskClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from jobs.ingest.run import IngestResult
    from jobs.normalize.dedupe import DedupeResult
    from jobs.pipeline import IngestRun

    fake = IngestRun(
        ingest=IngestResult(), dedupe=DedupeResult(new_job_ids=["a", "b"], duplicate_count=5)
    )
    monkeypatch.setattr(app_module, "ingest_and_store", lambda conn, settings: fake)
    resp = client.post("/ingest", follow_redirects=True)
    assert "2 new, 5 already seen" in resp.get_data(as_text=True)


SALES_ID = "fedcba9876543210"


def _score_both(db_path: Path) -> None:
    """The robotics job on top, the sales one below it."""
    conn = get_connection(db_path)
    with conn:
        conn.execute("UPDATE jobs SET relevance = CASE job_id WHEN ? THEN 9 ELSE 8 END", (JOB_ID,))
    conn.close()


def test_deciding_moves_to_the_next_job_and_can_be_undone(
    client: FlaskClient, paths: tuple[Path, Path]
) -> None:
    _score_both(paths[0])

    resp = client.post(f"/job/{JOB_ID}/status", data={"status": "skipped"})
    assert f"/job/{SALES_ID}" in resp.headers["Location"]
    page = client.get(resp.headers["Location"]).get_data(as_text=True)
    assert "Skipped: Graduate Robotics Engineer, Acme Robotics." in page
    assert "Undo" in page
    assert "To review <span>1</span>" in page

    client.post(f"/job/{JOB_ID}/status", data={"status": ""})
    assert "To review <span>2</span>" in client.get("/").get_data(as_text=True)


def test_deciding_the_last_job_goes_back_to_the_list(
    client: FlaskClient, paths: tuple[Path, Path]
) -> None:
    _score_both(paths[0])
    resp = client.post(f"/job/{SALES_ID}/status", data={"status": "applied"})
    assert resp.headers["Location"] == "/"
    assert client.post(f"/job/{JOB_ID}/status", data={"status": "hired"}).status_code == 400


def test_digest_id_is_found_from_any_list(client: FlaskClient) -> None:
    page = client.get(f"/?q={JOB_ID}").get_data(as_text=True)
    assert "1 result across all jobs" in page
    assert "Graduate Robotics Engineer" in page


def test_saving_a_letter_keeps_the_old_one_and_clears_the_warnings(
    client: FlaskClient, paths: tuple[Path, Path]
) -> None:
    letters = paths[1]
    generate.save_letter(
        letters, {"job_id": JOB_ID, "title": "T", "company": "Acme Robotics"}, "Old text."
    )
    (letters / f"{JOB_ID}.checks.json").write_text('["Led 200 people"]', encoding="utf-8")
    assert "Led 200 people" in client.get(f"/job/{JOB_ID}").get_data(as_text=True)

    client.post(f"/job/{JOB_ID}/letter/save", data={"letter": "New text.\r\n\r\nMore."})

    page = client.get(f"/job/{JOB_ID}").get_data(as_text=True)
    assert "New text.\n\nMore." in page
    assert "Led 200 people" not in page
    kept = [p.read_text(encoding="utf-8") for p in (letters / "previous").glob("*.md")]
    assert len(kept) == 1 and "Old text." in kept[0]

    # Unchanged text, and empty text, write nothing.
    client.post(f"/job/{JOB_ID}/letter/save", data={"letter": "New text.\n\nMore."})
    client.post(f"/job/{JOB_ID}/letter/save", data={"letter": " "})
    assert len(list((letters / "previous").glob("*.md"))) == 1


def test_download_saves_unsaved_edits_first(client: FlaskClient, paths: tuple[Path, Path]) -> None:
    generate.save_letter(
        paths[1], {"job_id": JOB_ID, "title": "T", "company": "Acme Robotics"}, "Old text."
    )
    resp = client.post(
        f"/job/{JOB_ID}/letter/save",
        data={"letter": "New text.", "then": "download"},
        follow_redirects=True,
    )
    assert resp.data[:2] == b"PK"
    assert "New text." in (paths[1] / f"{JOB_ID}.md").read_text(encoding="utf-8")


def test_sync_button_reports_the_result_and_failures(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "sync_from_github", lambda conn: SyncResult(3, 1, None))
    page = client.post("/sync", follow_redirects=True).get_data(as_text=True)
    assert "Synced with GitHub: 3 new jobs." in page

    def fail(conn: sqlite3.Connection) -> SyncResult:
        raise SyncError("Couldn't reach GitHub.")

    monkeypatch.setattr(app_module, "sync_from_github", fail)
    page = client.post("/sync", follow_redirects=True).get_data(as_text=True)
    assert "reach GitHub." in page


def test_header_warns_when_the_nightly_run_has_stopped(
    client: FlaskClient, paths: tuple[Path, Path]
) -> None:
    conn = get_connection(paths[0])
    log_run(conn, "sync", {"new_count": 0, "cloud_run_at": "2020-01-01T00:00:00+00:00"})
    conn.close()
    assert "Check the Actions tab" in client.get("/").get_data(as_text=True)


def test_ad_text_is_tidied_and_escaped() -> None:
    html = str(ad_html("**Duties**\n* entry\\-level <script>x</script>"))
    assert html == "<strong>Duties</strong>\n• entry-level &lt;script&gt;x&lt;/script&gt;"


def test_closing_text() -> None:
    today = date(2026, 12, 13)
    assert closing_text("2026-12-18", today) == "Closes in 5 days"
    assert closing_text("2026-12-13", today) == "Closes today"
    assert closing_text("2026-12-01", today).startswith("Closed ")
    assert closing_text("rolling", today) == ""
    assert closing_text(None, today) == ""


def test_only_one_task_at_a_time_and_a_crash_is_reported() -> None:
    runner = TaskRunner(background=False)
    seen: list[bool] = []

    def work() -> tuple[str, str]:
        seen.append(runner.start("second", lambda: ("x", "ok")))
        raise ValueError("boom")

    assert runner.start("first", work)
    assert seen == [False]
    assert runner.running is None
    outcome = runner.take_outcome()
    assert outcome is not None and outcome[1] == "error"
    assert runner.take_outcome() is None


def test_found_filter_limits_list_counts_and_keeps_the_sort(
    client: FlaskClient, paths: tuple[Path, Path]
) -> None:
    today = date.today()
    conn = get_connection(paths[0])
    with conn:
        for job_id, title, days_ago in (
            (JOB_ID, "Found Today", 0),
            ("fedcba9876543210", "Found Six Days Ago", 6),
            ("aaaaaaaaaaaaaaaa", "Found Last Week", 7),
        ):
            if get_job(conn, job_id) is None:
                _insert(conn, job_id=job_id)
            noon = datetime.combine(today - timedelta(days=days_ago), time(12)).astimezone(UTC)
            conn.execute(
                "UPDATE jobs SET title = ?, first_seen_at = ? WHERE job_id = ?",
                (title, noon.isoformat(timespec="seconds"), job_id),
            )
    conn.close()

    def shown(url: str) -> list[str]:
        page = client.get(url).get_data(as_text=True)
        return re.findall(r"<strong>(Found [^<]+)</strong>", page)

    everything = {"Found Today", "Found Six Days Ago", "Found Last Week"}
    assert set(shown("/?view=all")) == everything
    assert set(shown("/?view=all&found=week")) == {"Found Today", "Found Six Days Ago"}
    assert shown("/?view=all&found=today") == ["Found Today"]
    assert set(shown("/?view=all&found=nonsense")) == everything
    # A digest ID is found however old it is.
    assert shown("/?q=aaaaaaaaaaaaaaaa&found=today") == ["Found Last Week"]

    page = client.get("/?view=all&found=today&sort=company").get_data(as_text=True)
    assert "All jobs <span>1</span>" in page
    assert "sort=company&amp;min=&amp;source=&amp;found=week" in page  # switching keeps the sort
    assert '<input type="hidden" name="found" value="today">' in page  # sorting keeps the period
    page = client.get("/?view=applied&found=today").get_data(as_text=True)
    assert "Nothing in this list was found today" in page


def test_found_since_starts_at_local_midnight() -> None:
    start = found_since("week", date(2026, 12, 13))
    assert start is not None
    assert datetime.fromisoformat(start).astimezone().replace(tzinfo=None) == datetime(2026, 12, 7)
    assert found_since("") is None
