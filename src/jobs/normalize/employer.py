"""Tells an employer's own website apart from the job boards that host ads."""

from __future__ import annotations

from urllib.parse import urlparse

# Brands with many country domains (adzuna.com.au, au.indeed.com, ...).
_BOARD_LABELS = {"adzuna", "glassdoor", "gradconnection", "indeed", "jora", "linkedin", "seek"}

_BOARD_DOMAINS = (
    "applynow.net.au",
    "ashbyhq.com",
    "bamboohr.com",
    "breezy.hr",
    "dayforcehcm.com",
    "elmotalent.com.au",
    "employmenthero.com",
    "goo.gle",
    "greenhouse.io",
    "grnh.se",
    "icims.com",
    "jobadder.com",
    "lever.co",
    "livehire.com",
    "myworkdayjobs.com",
    "nga.net.au",
    "oraclecloud.com",
    "pageuppeople.com",
    "prosple.com",
    "recruitee.com",
    "smartrecruiters.com",
    "successfactors.com",
    "taleo.net",
    "teamtailor.com",
    "workable.com",
)


def employer_site(url: str | None) -> str | None:
    """The URL if it looks like the employer's own site, None for a job board,
    an applicant-tracking host or anything that isn't a web address."""
    url = (url or "").strip()
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or "." not in host:
        return None
    if _BOARD_LABELS & set(host.split(".")):
        return None
    if any(host == domain or host.endswith(f".{domain}") for domain in _BOARD_DOMAINS):
        return None
    return url
