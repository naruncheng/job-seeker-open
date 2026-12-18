"""LinkedIn/Indeed/Glassdoor via python-jobspy.

jobspy scrapes sites we don't control and that actively try to block
scrapers, so this wrapper is deliberately paranoid: a failed search keeps the
other results and is reported as degraded rather than killing the run
(CLAUDE.md §5), and we never touch these sites while logged in (CLAUDE.md §7 — jobspy is
read-only/anonymous).
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any

import pandas as pd

from jobs.config import Settings, user_agent
from jobs.ingest.base import split_terms
from jobs.ingest.schema import FetchIncomplete, RawJob
from jobs.normalize.employer import employer_site

logger = logging.getLogger(__name__)

PAUSE_SECONDS = 2.0  # between searches, per CLAUDE.md §7


def _searches(cfg: dict[str, Any]) -> list[tuple[str, str]]:
    """(search term, location) pairs, one per OR-separated term."""
    groups = [cfg, *(cfg.get("extra_searches") or [])]
    return [
        (term, group.get("location", ""))
        for group in groups
        for term in split_terms(group.get("search_term", ""))
    ]


def fetch(settings: Settings) -> list[RawJob]:
    cfg = settings.get("ingest", "jobspy", default={})
    site_names = cfg.get("site_names", ["indeed"])
    results_wanted = int(cfg.get("results_wanted", 20))
    hours_old = cfg.get("hours_old")
    # LinkedIn's search results carry no description; this makes jobspy open each
    # posting (one extra request per LinkedIn job) so scoring/letters see the ad.
    linkedin_fetch_description = bool(cfg.get("linkedin_fetch_description", True))

    try:
        from jobspy import scrape_jobs
    except ImportError as exc:
        raise FetchIncomplete(["jobspy (not installed)"]) from exc

    searches = _searches(cfg)
    jobs: dict[str, RawJob] = {}  # by URL: the same ad turns up under several terms
    problems: list[str] = []
    started = False
    for site in site_names:
        found = failed = 0
        for term, location in searches:
            if started:
                time.sleep(PAUSE_SECONDS)
            started = True
            try:
                df = scrape_jobs(
                    site_name=[site],
                    search_term=term,
                    location=location,
                    results_wanted=results_wanted,
                    hours_old=hours_old,
                    country_indeed="Australia",
                    linkedin_fetch_description=linkedin_fetch_description,
                    user_agent=user_agent(),
                )
            except Exception:
                logger.exception("jobspy: %s search for %r failed", site, term)
                failed += 1
                continue
            for _, row in df.iterrows() if df is not None else ():
                try:
                    job = _row_to_raw_job(row)
                except Exception:
                    logger.exception("jobspy: skipping one malformed row")
                    continue
                found += 1
                jobs.setdefault(job.url, job)
        if failed:
            problems.append(f"{site} ({failed} of {len(searches)} searches failed)")
        elif not found:
            # jobspy logs a block (HTTP 429/403) and returns nothing rather than
            # raising, so a site with zero results for every term is suspect.
            problems.append(f"{site} (no results, may be blocked)")

    if problems:
        raise FetchIncomplete(problems, list(jobs.values()))
    return list(jobs.values())


def _clean(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


def _row_to_raw_job(row: pd.Series) -> RawJob:
    site = _clean(row.get("site")) or "jobspy"
    date_posted = _clean(row.get("date_posted"))
    return RawJob(
        source=f"jobspy:{site}",
        source_id=str(_clean(row.get("id"))) if _clean(row.get("id")) is not None else None,
        title=str(_clean(row.get("title")) or "").strip(),
        company=str(_clean(row.get("company")) or "").strip(),
        location_raw=_clean(row.get("location")),
        url=str(_clean(row.get("job_url")) or ""),
        company_url=employer_site(_clean(row.get("company_url_direct")))
        or employer_site(_clean(row.get("job_url_direct"))),
        description=_clean(row.get("description")),
        salary_min=_clean(row.get("min_amount")),
        salary_max=_clean(row.get("max_amount")),
        salary_currency=_clean(row.get("currency")),
        posted_at=str(date_posted) if date_posted is not None else None,
        remote=bool(_clean(row.get("is_remote")))
        if _clean(row.get("is_remote")) is not None
        else None,
    )
