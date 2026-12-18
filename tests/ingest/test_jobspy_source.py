from __future__ import annotations

import sys
import types
from typing import Any

import pandas as pd
import pytest

from jobs.config import Settings
from jobs.ingest import jobspy_source
from jobs.ingest.run import run_all
from jobs.ingest.schema import FetchIncomplete


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobspy_source, "PAUSE_SECONDS", 0)


def _install_fake_jobspy(monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]]) -> None:
    module = types.ModuleType("jobspy")

    def scrape_jobs(**kwargs: Any) -> pd.DataFrame:
        calls.append(kwargs)
        return pd.DataFrame(
            [
                {
                    "site": "linkedin",
                    "id": "1",
                    "title": "Robotics Engineer",
                    "company": "Acme",
                    "location": "Melbourne",
                    "job_url": "https://example.com/1",
                    "description": "Full ad text",
                }
            ]
        )

    module.scrape_jobs = scrape_jobs  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jobspy", module)


def test_fetches_linkedin_descriptions_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    _install_fake_jobspy(monkeypatch, calls)

    jobs = jobspy_source.fetch(Settings(raw={"ingest": {"jobspy": {"site_names": ["linkedin"]}}}))

    assert calls[0]["linkedin_fetch_description"] is True
    assert jobs[0].description == "Full ad text"


def test_linkedin_description_fetch_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    _install_fake_jobspy(monkeypatch, calls)
    settings = Settings(raw={"ingest": {"jobspy": {"linkedin_fetch_description": False}}})

    jobspy_source.fetch(settings)

    assert calls[0]["linkedin_fetch_description"] is False


def _install(monkeypatch: pytest.MonkeyPatch, scrape_jobs: Any) -> None:
    module = types.ModuleType("jobspy")
    module.scrape_jobs = scrape_jobs  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jobspy", module)


def _row(site: str, url: str, **extra: Any) -> dict[str, Any]:
    return {
        "site": site,
        "id": url,
        "title": "Engineer",
        "company": "Acme",
        "job_url": url,
        **extra,
    }


def test_each_term_is_searched_on_its_own_and_repeats_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    _install_fake_jobspy(monkeypatch, calls)
    cfg = {
        "site_names": ["linkedin"],
        "search_term": "robotics OR mechatronics",
        "location": "Melbourne, Australia",
        "extra_searches": [{"search_term": "graduate engineer", "location": "Australia"}],
    }

    jobs = jobspy_source.fetch(Settings(raw={"ingest": {"jobspy": cfg}}))

    assert [(c["search_term"], c["location"]) for c in calls] == [
        ("robotics", "Melbourne, Australia"),
        ("mechatronics", "Melbourne, Australia"),
        ("graduate engineer", "Australia"),
    ]
    assert len(jobs) == 1


def test_blocked_site_is_reported_and_the_other_site_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    def scrape_jobs(**kwargs: Any) -> pd.DataFrame:
        site = kwargs["site_name"][0]
        # A blocked site looks exactly like this: no exception, no rows.
        return pd.DataFrame([_row(site, "https://x.com/1")] if site == "indeed" else [])

    _install(monkeypatch, scrape_jobs)
    cfg = {"site_names": ["linkedin", "indeed"], "search_term": "a OR b"}
    settings = Settings(raw={"ingest": {"sources": ["jobspy"], "jobspy": cfg}})

    result = run_all(settings)

    assert result.source_counts == {"jobspy": 1}
    assert result.degraded_sources == ["linkedin (no results, may be blocked)"]


def test_one_failed_search_keeps_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    def scrape_jobs(**kwargs: Any) -> pd.DataFrame:
        if kwargs["search_term"] == "a":
            raise RuntimeError("429")
        return pd.DataFrame([_row("indeed", "https://x.com/1")])

    _install(monkeypatch, scrape_jobs)
    cfg = {"site_names": ["indeed"], "search_term": "a OR b"}
    with pytest.raises(FetchIncomplete) as caught:
        jobspy_source.fetch(Settings(raw={"ingest": {"jobspy": cfg}}))

    assert len(caught.value.jobs) == 1
    assert caught.value.problems == ["indeed (1 of 2 searches failed)"]


def test_employer_site_is_kept_but_not_a_job_board(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        _row("indeed", "https://x.com/1", company_url_direct="https://www.acme.com.au"),
        _row("linkedin", "https://x.com/2", job_url_direct="https://careers.acme.com/jobs/2"),
        _row("linkedin", "https://x.com/3", job_url_direct="https://acme.wd3.myworkdayjobs.com/3"),
        _row("linkedin", "https://x.com/4", job_url_direct="https://au.indeed.com/viewjob?jk=4"),
    ]
    _install(monkeypatch, lambda **kwargs: pd.DataFrame(rows))

    jobs = jobspy_source.fetch(Settings(raw={"ingest": {"jobspy": {"site_names": ["indeed"]}}}))

    assert [job.company_url for job in jobs] == [
        "https://www.acme.com.au",
        "https://careers.acme.com/jobs/2",
        None,
        None,
    ]
