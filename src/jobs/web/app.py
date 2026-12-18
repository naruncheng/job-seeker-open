"""Local web UI over the same db, stages and outputs as the CLI.

Binds to localhost only and is meant for one person at their own PC; it is
not a hosted service. POSTs from other origins are refused so a random web
page can't make the browser trigger paid LLM calls here.
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from markupsafe import Markup, escape
from werkzeug.wrappers import Response

from jobs.config import load_settings
from jobs.db import (
    DEFAULT_DB_PATH,
    STATUSES,
    count_jobs,
    get_connection,
    get_job,
    get_latest_run,
    get_latest_run_time,
    list_jobs,
    migrate,
    set_status,
    update_description,
)
from jobs.digest.dates import format_date
from jobs.letters import generate
from jobs.letters.generate import looks_truncated
from jobs.letters.jd_fetch import fetch_job_description
from jobs.normalize.dedupe import add_manual_job
from jobs.pipeline import ingest_and_store, score_and_log
from jobs.sync import SyncError, sync_from_github
from jobs.web.tasks import Outcome, TaskRunner

PAGE_SIZE = 50
_JOB_ID_RE = re.compile(r"^[0-9a-f]{16}$")
SOURCES = {"manual": "Added by me", "adzuna": "Adzuna", "jobspy": "LinkedIn and Indeed"}
SORTS = {"score": "Best match", "closing": "Closing soon", "newest": "Newest", "company": "Company"}
VIEWS = {
    "review": "To review",
    "shortlisted": "Shortlist",
    "applied": "Applied",
    "all": "All jobs",
}
# When a job was first found: label, and how many days back from today.
FOUND = {"week": ("This week", 6), "today": ("Today", 0)}
STATUS_DONE = {"shortlisted": "Shortlisted", "applied": "Marked as applied", "skipped": "Skipped"}
ADD_FIELDS = ("title", "company", "url", "location", "description")
DOCX_MIMETYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
# The nightly run is daily; past this, something is wrong with it.
STALE_AFTER = timedelta(hours=36)
_MD_ESCAPE_RE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!>|&])")
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_MD_BULLET_RE = re.compile(r"^[ \t]*[*-][ \t]+", re.MULTILINE)


def ad_html(text: str | None) -> Markup:
    """Job-board ads arrive as escaped markdown ('entry\\-level', '**Duties**').
    Shows the bold and bullets, escapes everything else."""
    plain = _MD_ESCAPE_RE.sub(r"\1", text or "")
    plain = re.sub(r"\n\s*\n", "\n\n", _MD_BULLET_RE.sub("• ", plain))
    plain = re.sub(r"\n\s*(?=•)", "\n", plain)  # ads often double-space their lists
    return Markup(_MD_BOLD_RE.sub(r"<strong>\1</strong>", str(escape(plain))))


def local_time(value: str | None) -> str:
    """'2026-12-12T19:24:00+00:00' -> 'today, 6:24 am' in this PC's time zone."""
    if not value:
        return ""
    moment = datetime.fromisoformat(value).astimezone()
    days = (datetime.now().astimezone().date() - moment.date()).days
    day = {0: "today", 1: "yesterday"}.get(days) or f"{moment.day} {moment:%b}"
    return f"{day}, {moment.hour % 12 or 12}:{moment:%M} {'am' if moment.hour < 12 else 'pm'}"


def found_since(period: str, today: date | None = None) -> str | None:
    """Local midnight at the start of `period`, in UTC to compare with `first_seen_at`.

    "This week" is today and the six days before, so it isn't empty on a Monday.
    """
    if period not in FOUND:
        return None
    first_day = (today or date.today()) - timedelta(days=FOUND[period][1])
    return datetime.combine(first_day, time()).astimezone(UTC).isoformat(timespec="seconds")


def closing_text(deadline: str | None, today: date | None = None) -> str:
    """'Closes in 5 days', or '' when the ad gave no usable date."""
    try:
        closes = date.fromisoformat((deadline or "")[:10])
    except ValueError:
        return ""
    days = (closes - (today or date.today())).days
    if days < 0:
        return f"Closed {format_date(deadline)}"
    return {0: "Closes today", 1: "Closes tomorrow"}.get(days, f"Closes in {days} days")


def create_app(
    db_path: Path = DEFAULT_DB_PATH, letters_dir: Path | None = None, background: bool = True
) -> Flask:
    app = Flask(__name__)
    app.secret_key = os.urandom(24)
    app.config["TRUSTED_HOSTS"] = ["localhost", "127.0.0.1"]
    app.jinja_env.filters["date"] = format_date
    app.jinja_env.filters["ad"] = ad_html
    app.jinja_env.filters["local_time"] = local_time
    app.jinja_env.filters["closing"] = closing_text
    tasks = TaskRunner(background=background)

    def letters_path() -> Path:
        return letters_dir or generate.LETTERS_DIR

    init_conn = get_connection(db_path)
    migrate(init_conn)
    init_conn.close()

    def db() -> sqlite3.Connection:
        if "db" not in g:
            g.db = get_connection(db_path)
        conn: sqlite3.Connection = g.db
        return conn

    @app.teardown_appcontext
    def close_db(_exc: BaseException | None) -> None:
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    @app.before_request
    def refuse_cross_origin_posts() -> None:
        if request.method != "POST":
            return
        origin = request.headers.get("Origin") or request.headers.get("Referer")
        if origin and urlparse(origin).netloc != request.host:
            abort(403)

    @app.context_processor
    def header() -> dict[str, Any]:
        """What the bar at the top of every page shows."""
        if not tasks.running and (outcome := tasks.take_outcome()):
            flash(*outcome)
        sync = get_latest_run(db(), "sync") or {}
        cloud_run = sync.get("cloud_run_at")
        stale = cloud_run is not None and (
            datetime.now(UTC) - datetime.fromisoformat(cloud_run) > STALE_AFTER
        )
        return {
            "running": tasks.running,
            "synced_at": get_latest_run_time(db(), "sync"),
            "sync_new": sync.get("new_count", 0),
            "cloud_run": cloud_run,
            "cloud_stale": stale,
        }

    def require_job(job_id: str) -> dict[str, Any]:
        if not _JOB_ID_RE.match(job_id):
            abort(404)
        job = get_job(db(), job_id)
        if job is None:
            abort(404)
        return job

    def letter_body(job_id: str) -> str | None:
        md_path = letters_path() / f"{job_id}.md"
        if not md_path.exists():
            return None
        lines = md_path.read_text(encoding="utf-8").splitlines()
        if lines and lines[0].startswith("# "):
            lines = lines[1:]
        return "\n".join(lines).strip()

    def checks_path(job_id: str) -> Path:
        """Claims the fact-check couldn't confirm, shown until the letter is edited."""
        return letters_path() / f"{job_id}.checks.json"

    def letter_checks(job_id: str) -> list[str]:
        path = checks_path(job_id)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def list_args() -> dict[str, Any]:
        """The list's filters from the URL or form, leaving out empty or unknown ones."""
        values = request.values
        args = {
            "view": values.get("view", "") if values.get("view") in VIEWS else "",
            "q": values.get("q", "").strip(),
            "sort": values.get("sort", "") if values.get("sort") in SORTS else "",
            "source": values.get("source", "") if values.get("source") in SOURCES else "",
            "found": values.get("found", "") if values.get("found") in FOUND else "",
            "min": values.get("min", "") if values.get("min", "").isdigit() else "",
        }
        return {k: v for k, v in args.items() if v}

    threshold = int(load_settings().get("scoring", "threshold", default=7))

    def query_jobs(
        args: dict[str, Any], limit: int = PAGE_SIZE, offset: int = 0
    ) -> tuple[list[sqlite3.Row], int]:
        query = args.get("q", "")
        return list_jobs(
            db(),
            query=query,
            min_relevance=int(args["min"]) if "min" in args else None,
            source=args.get("source"),
            # A search looks everywhere, so a digest ID is found whatever list it's on.
            found_since=None if query else found_since(args.get("found", "")),
            view="all" if query else args.get("view", "review"),
            threshold=threshold,
            sort=args.get("sort", "score"),
            limit=limit,
            offset=offset,
        )

    def workspace(job: dict[str, Any] | None) -> str:
        args = list_args()
        page = max(request.args.get("page", 1, type=int) or 1, 1)
        found = "" if "q" in args else args.get("found", "")
        rows, total = query_jobs(args, offset=(page - 1) * PAGE_SIZE)
        chosen = job is not None
        if job is None and rows:
            job = get_job(db(), rows[0]["job_id"])
        letter = letter_body(job["job_id"]) if job else None
        return render_template(
            "workspace.html",
            rows=rows,
            total=total,
            page=page,
            pages=max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1),
            args=args,
            view="all" if "q" in args else args.get("view", "review"),
            views=VIEWS,
            view_counts={v: query_jobs({"view": v, "found": found}, limit=1)[1] for v in VIEWS},
            found=found,
            periods={"": "Any time"} | {key: label for key, (label, _) in FOUND.items()},
            sorts=SORTS,
            sources=SOURCES,
            lettered={p.stem for p in letters_path().glob("*.md")},
            job=job,
            chosen=chosen,
            truncated=job is not None and looks_truncated(job["description"]),
            letter=letter,
            checks=letter_checks(job["job_id"]) if job and letter else [],
            any_jobs=count_jobs(db()) > 0,
        )

    def start_task(label: str, work: Callable[[sqlite3.Connection], Outcome]) -> Response:
        def with_connection() -> Outcome:
            conn = get_connection(db_path)
            try:
                return work(conn)
            finally:
                conn.close()

        if not tasks.start(label, with_connection):
            flash(f"Still busy: {tasks.running}. Try again when it's done.", "error")
        return redirect(url_for("jobs_list", **list_args()))

    @app.get("/")
    def jobs_list() -> str:
        return workspace(None)

    @app.get("/job/<job_id>")
    def job_detail(job_id: str) -> str:
        return workspace(require_job(job_id))

    @app.get("/task")
    def task_status() -> Response:
        return jsonify(running=tasks.running)

    @app.post("/sync")
    def sync() -> Response:
        def work(conn: sqlite3.Connection) -> Outcome:
            try:
                result = sync_from_github(conn)
            except SyncError as exc:
                return str(exc), "error"
            jobs = "job" if result.new_count == 1 else "jobs"
            return f"Synced with GitHub: {result.new_count} new {jobs}.", "ok"

        return start_task("Syncing with GitHub", work)

    @app.post("/ingest")
    def ingest() -> Response:
        def work(conn: sqlite3.Connection) -> Outcome:
            run = ingest_and_store(conn, load_settings())
            message = (
                f"Found {len(run.ingest.jobs)} listings: {run.dedupe.new_count} new, "
                f"{run.dedupe.duplicate_count} already seen."
            )
            if run.dedupe.new_count:
                message += " Score them to see the good ones under To review."
            if run.ingest.degraded_sources:
                message += f" Problems: {', '.join(run.ingest.degraded_sources)}."
                return message, "error"
            return message, "ok"

        return start_task("Searching the job sites, about 8 minutes", work)

    @app.post("/score")
    def score() -> Response:
        def work(conn: sqlite3.Connection) -> Outcome:
            result = score_and_log(conn, load_settings())
            if result.degraded_reason and not result.jobs_considered:
                return f"Scoring skipped: {result.degraded_reason}", "error"
            message = f"Scored {result.scored_count} jobs (${result.spend_usd:.3f})."
            if result.skipped_count:
                message += f" {result.skipped_count} couldn't be scored."
            return message, "error" if result.degraded_reason else "ok"

        return start_task("Scoring new jobs", work)

    @app.route("/add", methods=["GET", "POST"])
    def add() -> str | Response:
        form = {k: request.form.get(k, "").strip() for k in ADD_FIELDS}
        if request.method == "GET":
            return render_template("add.html", form=form)

        missing = [k for k in ("title", "company", "url") if not form[k]]
        if missing:
            flash(f"Please fill in: {', '.join(missing)}.", "error")
            return render_template("add.html", form=form)
        if urlparse(form["url"]).scheme not in ("http", "https"):
            flash("The link should start with http:// or https://.", "error")
            return render_template("add.html", form=form)

        description = form["description"] or None
        if description is None:
            description, spend = fetch_job_description(form["url"])
            if description is None:
                flash(
                    "Couldn't read the ad from that link (LinkedIn, Indeed and most job boards "
                    "block this). Paste the ad text into the box below instead.",
                    "error",
                )
                return render_template("add.html", form=form, focus_description=True)
            flash(f"Read the ad from the link (${spend:.4f}).", "ok")

        job_id, is_new = add_manual_job(
            db(),
            load_settings(),
            title=form["title"],
            company=form["company"],
            url=form["url"],
            location=form["location"] or None,
            description=description,
        )
        if is_new:
            set_status(db(), job_id, "shortlisted")
        else:
            flash("That job was already saved. Here it is.", "ok")
        view = "shortlisted" if is_new else "all"
        return redirect(url_for("job_detail", job_id=job_id, view=view))

    @app.post("/job/<job_id>/status")
    def change_status(job_id: str) -> Response:
        job = require_job(job_id)
        status = request.form.get("status") or None
        if status is not None and status not in STATUSES:
            abort(400)
        args = list_args()
        ids = [row["job_id"] for row in query_jobs(args, limit=-1)[0]]
        set_status(db(), job_id, status)
        if status is None:
            flash(f"{job['title']} is back to undecided.", "ok")
            return redirect(url_for("job_detail", job_id=job_id, **args))

        flash(f"{STATUS_DONE[status]}: {job['title']}, {job['company']}.", f"undo:{job_id}")
        # Move on to the next one, so a list can be worked through in one go.
        remaining = {row["job_id"] for row in query_jobs(args, limit=-1)[0]}
        if job_id in remaining:
            return redirect(url_for("job_detail", job_id=job_id, **args))
        below = ids[ids.index(job_id) + 1 :] if job_id in ids else []
        if below:
            return redirect(url_for("job_detail", job_id=below[0], **args))
        return redirect(url_for("jobs_list", **args))

    @app.post("/job/<job_id>/letter")
    def make_letter(job_id: str) -> Response:
        require_job(job_id)
        pasted = request.form.get("description", "").strip()
        if pasted:
            update_description(db(), job_id, pasted)
        result = generate.run_letter(db(), job_id)
        if result.generated:
            flash(f"Letter written (${result.spend_usd:.3f}). Read it before you send it.", "ok")
            if summary := result.coverage_summary():
                flash(summary, "ok")
            if result.corrected_claims:
                flash(
                    f"Fact-check corrected {result.corrected_claims} claim(s) that your resume "
                    "or the ad didn't support.",
                    "ok",
                )
            checks_path(job_id).write_text(json.dumps(result.unverified_claims), encoding="utf-8")
        else:
            flash(f"Letter not generated: {result.skipped_reason}", "error")
        return redirect(url_for("job_detail", job_id=job_id, **list_args()))

    @app.post("/job/<job_id>/letter/save")
    def save_letter(job_id: str) -> Response:
        job = require_job(job_id)
        download = request.form.get("then") == "download"
        text = request.form.get("letter", "").replace("\r\n", "\n").strip()
        if not text:
            flash("The letter is empty, so nothing was saved.", "error")
        elif text != letter_body(job_id):
            generate.save_letter(letters_path(), job, text)
            checks_path(job_id).unlink(missing_ok=True)
            if not download:
                flash("Letter saved.", "ok")
        if text and download:
            return redirect(url_for("download_letter", job_id=job_id, ext="docx"))
        return redirect(url_for("job_detail", job_id=job_id, **list_args()))

    @app.get("/job/<job_id>/letter.<ext>")
    def download_letter(job_id: str, ext: str) -> Response:
        job = require_job(job_id)
        if ext not in ("md", "docx"):
            abort(404)
        body = letter_body(job_id)
        if body is None:
            abort(404)
        stem = generate.letter_filename(job["company"], date.today().year).removesuffix(".docx")
        if ext == "md":
            md_path = letters_path() / f"{job_id}.md"
            return send_file(md_path.resolve(), as_attachment=True, download_name=f"{stem}.md")
        # Built from the saved letter text, so it works even if the .docx was moved.
        return send_file(
            io.BytesIO(generate.docx_bytes(body, generate.author_name(), generate.portfolio_url())),
            as_attachment=True,
            download_name=f"{stem}.docx",
            mimetype=DOCX_MIMETYPE,
        )

    return app
