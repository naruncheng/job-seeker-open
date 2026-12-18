"""The common shape every ingest source normalizes into."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class FetchIncomplete(RuntimeError):
    """A source worked only partly, or not at all for a known reason.

    Carries whatever was fetched plus a short label per problem, so the run
    keeps the jobs and still reports the source as degraded. Labels end up in
    the digest: never put a URL in one (Adzuna's contain the API key).
    """

    def __init__(self, problems: list[str], jobs: list[RawJob] | None = None) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems
        self.jobs = jobs or []


class RawJob(BaseModel):
    """A job listing as read from a source, before dedupe/normalize/score."""

    model_config = ConfigDict(frozen=True)

    source: str = Field(description="Ingest source name, e.g. 'greenhouse', 'adzuna'.")
    source_id: str | None = Field(default=None, description="ID within the source, if any.")
    title: str
    company: str
    location_raw: str | None = None
    url: str
    company_url: str | None = Field(
        default=None, description="The employer's own website, when the source gives it."
    )
    description: str | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    posted_at: str | None = Field(default=None, description="ISO 8601 date/time if known.")
    remote: bool | None = None
