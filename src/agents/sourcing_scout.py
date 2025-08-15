# src/agents/sourcing_scout.py
# ------------------------------------------------------------------------------
# Sourcing Scout
# - Discovers jobs from public ATS sources (Greenhouse, Lever)
# - Optionally ingests saved-search job alerts from email (e.g., Wellfound/LinkedIn)
# - Normalizes to a common schema and writes a cache JSON
#
# No scraping. Only public GET endpoints and email-alert parsing.
#
# Env (overrides):
#   COMPANIES_FILE=./configs/companies.yaml
#   CACHE_DIR=./data/cache
#   GREENHOUSE_BOARDS=openai,stripe,databricks
#   LEVER_COMPANIES=figma,notion
#   WELLFOUND_ALERT_QUERY=from:notifications@wellfound.com subject:alert newer_than:7d
#
# Typical usage:
#   from src.agents.sourcing_scout import SourcingScout
#   scout = SourcingScout()
#   jobs = scout.discover()  # list of normalized jobs
#   scout.save(jobs)         # -> ./data/cache/discovered_jobs.json
# ------------------------------------------------------------------------------

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

# ── Logging ────────────────────────────────────────────────────────────────────
try:
    from src.core.logging import get_logger
except Exception:
    import logging

    def get_logger(name: str):
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
        return logging.getLogger(name)

LOG = get_logger("sourcing_scout")

# ── External tools (your project modules) ──────────────────────────────────────
try:
    from src.tools.ats_greenhouse import fetch_greenhouse_jobs  # (board_token) -> list[dict]
except Exception:  # fallback stub
    def fetch_greenhouse_jobs(board_token: str) -> List[Dict[str, Any]]:
        LOG.warning("ats_greenhouse.fetch_greenhouse_jobs not available; skipping %s", board_token)
        return []

try:
    from src.tools.ats_lever import fetch_lever_jobs  # (company) -> list[dict]
except Exception:
    def fetch_lever_jobs(company: str) -> List[Dict[str, Any]]:
        LOG.warning("ats_lever.fetch_lever_jobs not available; skipping %s", company)
        return []

try:
    from src.tools.gmail_ingest import parse_alert_emails  # (query:str|None) -> list[dict]
except Exception:
    def parse_alert_emails(query: Optional[str] = None) -> List[Dict[str, Any]]:
        LOG.info("gmail_ingest.parse_alert_emails not available; skipping email alerts")
        return []

# ── Optional YAML loader ───────────────────────────────────────────────────────
try:
    import yaml  # type: ignore
except Exception:
    yaml = None  # we'll handle missing yaml gracefully


# ── Config helpers ─────────────────────────────────────────────────────────────
def _env(name: str, default: Optional[str] = None) -> str:
    val = os.getenv(name, default)
    if val is None:
        raise RuntimeError(f"Missing env var: {name}")
    return val


COMPANIES_FILE = os.getenv("COMPANIES_FILE", "./configs/companies.yaml")
CACHE_DIR = os.getenv("CACHE_DIR", "./data/cache")
DEFAULT_OUT = os.path.join(CACHE_DIR, "discovered_jobs.json")


# ── Utilities ──────────────────────────────────────────────────────────────────
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\u00A0]+")


def _html_to_text(html: str) -> str:
    if not html:
        return ""
    # quick & dirty de-HTML for JD content
    txt = _HTML_TAG_RE.sub(" ", html)
    txt = txt.replace("&nbsp;", " ").replace("&amp;", "&")
    txt = re.sub(r"\s+\n", "\n", txt)
    return _WS_RE.sub(" ", txt).strip()


def _norm(x: Optional[str]) -> str:
    return (x or "").strip()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _hash_id(*parts: str) -> str:
    base = "|".join(p.strip().lower() for p in parts if p is not None)
    return hashlib.sha1(base.encode("utf-8")).hexdigest()


def _ensure_dir(path: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.exists(d):
        os.makedirs(d, exist_ok=True)


# ── Company targets loader ─────────────────────────────────────────────────────
def _load_targets(companies_file: str) -> Dict[str, List[str]]:
    """
    Returns:
      {
        "greenhouse": ["board_token", ...],
        "lever": ["company", ...]
      }
    """
    gh_env = [s for s in _env("GREENHOUSE_BOARDS", "").split(",") if s.strip()]
    lv_env = [s for s in _env("LEVER_COMPANIES", "").split(",") if s.strip()]

    gh: List[str] = []
    lv: List[str] = []

    if os.path.exists(companies_file) and yaml is not None:
        try:
            with open(companies_file, "r", encoding="utf-8") as fh:
                doc = yaml.safe_load(fh) or {}
            gh = list(doc.get("greenhouse", {}).get("boards", []) or [])
            lv = list(doc.get("lever", {}).get("companies", []) or [])
        except Exception as e:
            LOG.warning("Failed to read %s: %s", companies_file, e)

    # env overrides (union, keeping order: YAML then env uniques)
    for tok in gh_env:
        if tok not in gh:
            gh.append(tok)
    for comp in lv_env:
        if comp not in lv:
            lv.append(comp)

    return {"greenhouse": gh, "lever": lv}


# ── Normalizers ────────────────────────────────────────────────────────────────
def _normalize_greenhouse(job: Dict[str, Any], board_token: str) -> Dict[str, Any]:
    """
    Greenhouse job JSON (subset):
      title, location: { name }, absolute_url, content (HTML), updated_at, id
    """
    title = _norm(job.get("title"))
    company = _norm(board_token)  # token is typically the company's board slug
    location = _norm((job.get("location") or {}).get("name"))
    jd_html = (job.get("content") or "") or (job.get("content_html") or "")
    jd_text = _html_to_text(jd_html)
    url = _norm(job.get("absolute_url"))
    posted = _norm(job.get("updated_at") or job.get("created_at"))
    src_id = str(job.get("id", ""))

    return {
        "id": _hash_id("gh", src_id or url or title, company, location),
        "source": "greenhouse",
        "source_ref": {"board_token": board_token, "job_id": src_id},
        "company": company,
        "title": title,
        "location": location,
        "jd_text": jd_text,
        "apply_url": url,
        "posted_date": posted or None,
        "collected_at": _now_iso(),
        "extras": {"raw_location": job.get("location"), "absolute_url": url},
    }


def _normalize_lever(job: Dict[str, Any], company: str) -> Dict[str, Any]:
    """
    Lever postings JSON (subset):
      text (title), categories.location, descriptionPlain|description (HTML), applyUrl, createdAt, id
    """
    title = _norm(job.get("text") or job.get("title"))
    location = _norm((job.get("categories") or {}).get("location"))
    jd_plain = job.get("descriptionPlain")
    jd_html = job.get("description")
    jd_text = _html_to_text(jd_html) if (jd_html and not jd_plain) else _norm(jd_plain or "")
    url = _norm(job.get("applyUrl") or job.get("hostedUrl") or job.get("urls", {}).get("apply"))
    posted = _norm(job.get("createdAt") or job.get("created_at"))
    src_id = str(job.get("id", ""))

    return {
        "id": _hash_id("lv", src_id or url or title, company, location),
        "source": "lever",
        "source_ref": {"company": company, "job_id": src_id},
        "company": _norm(company),
        "title": title,
        "location": location,
        "jd_text": jd_text,
        "apply_url": url,
        "posted_date": posted or None,
        "collected_at": _now_iso(),
        "extras": {"categories": job.get("categories"), "urls": job.get("urls")},
    }


def _normalize_email_lead(item: Dict[str, Any]) -> Dict[str, Any]:
    """
    Email alert item (you control the fields in gmail_ingest.parse_alert_emails()).
    Expected keys: title, company, location, link, snippet, source
    """
    title = _norm(item.get("title"))
    company = _norm(item.get("company"))
    location = _norm(item.get("location"))
    url = _norm(item.get("link"))
    snippet = _norm(item.get("snippet"))
    source = _norm(item.get("source") or "email")

    return {
        "id": _hash_id("em", url or title, company, location),
        "source": source,
        "source_ref": {"email_thread_id": item.get("thread_id")},
        "company": company,
        "title": title,
        "location": location,
        "jd_text": snippet,  # only a teaser; full JD is on the external page
        "apply_url": url,
        "posted_date": None,  # avoid guessing from "X days ago"
        "collected_at": _now_iso(),
        "extras": {"sender": item.get("from"), "subject": item.get("subject")},
    }


# ── Sourcing Scout ─────────────────────────────────────────────────────────────
@dataclass
class SourcingResult:
    items: List[Dict[str, Any]]
    stats: Dict[str, int]


class SourcingScout:
    def __init__(
        self,
        companies_file: str = COMPANIES_FILE,
        cache_dir: str = CACHE_DIR,
        wellfound_query: Optional[str] = os.getenv("WELLFOUND_ALERT_QUERY", None),
    ) -> None:
        self.companies_file = companies_file
        self.cache_dir = cache_dir
        self.wellfound_query = wellfound_query

    # Main entry ----------------------------------------------------------------
    def discover(self) -> List[Dict[str, Any]]:
        targets = _load_targets(self.companies_file)
        gh_targets = targets.get("greenhouse", [])
        lv_targets = targets.get("lever", [])

        LOG.info("Targets → Greenhouse: %d | Lever: %d", len(gh_targets), len(lv_targets))

        discovered: List[Dict[str, Any]] = []
        stats = {"greenhouse": 0, "lever": 0, "email": 0}

        # 1) Greenhouse
        for token in gh_targets:
            try:
                rows = fetch_greenhouse_jobs(token) or []
                for j in rows:
                    discovered.append(_normalize_greenhouse(j, token))
                stats["greenhouse"] += len(rows)
                LOG.info("Greenhouse: %s → %d jobs", token, len(rows))
            except Exception as e:
                LOG.warning("Greenhouse fetch failed for %s: %s", token, e)

        # 2) Lever
        for company in lv_targets:
            try:
                rows = fetch_lever_jobs(company) or []
                for j in rows:
                    discovered.append(_normalize_lever(j, company))
                stats["lever"] += len(rows)
                LOG.info("Lever: %s → %d jobs", company, len(rows))
            except Exception as e:
                LOG.warning("Lever fetch failed for %s: %s", company, e)

        # 3) Email alerts (Wellfound/LinkedIn saved searches)
        if self.wellfound_query:
            try:
                leads = parse_alert_emails(self.wellfound_query) or []
                for it in leads:
                    discovered.append(_normalize_email_lead(it))
                stats["email"] += len(leads)
                LOG.info("Email alerts: %d leads via query='%s'", len(leads), self.wellfound_query)
            except Exception as e:
                LOG.warning("Email ingest failed: %s", e)
        else:
            # Even if query not provided, allow default parser (it may have its own default)
            try:
                leads = parse_alert_emails(None) or []
                for it in leads:
                    discovered.append(_normalize_email_lead(it))
                if leads:
                    stats["email"] += len(leads)
                    LOG.info("Email alerts (default): %d leads", len(leads))
            except Exception as e:
                pass  # silent if not configured

        # 4) Deduplicate by (company,title,location,apply_url)
        deduped = self._dedupe(discovered)
        LOG.info("Discovered=%d → Deduped=%d | Stats=%s", len(discovered), len(deduped), stats)

        return deduped

    # Save to cache -------------------------------------------------------------
    def save(self, items: List[Dict[str, Any]], out_path: str = DEFAULT_OUT) -> str:
        _ensure_dir(out_path)
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(items, fh, ensure_ascii=False, indent=2)
        LOG.info("Wrote %d jobs → %s", len(items), out_path)
        return out_path

    # Helpers -------------------------------------------------------------------
    def _dedupe(self, items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        seen: set[str] = set()
        unique: List[Dict[str, Any]] = []
        for it in items:
            key = _hash_id(it.get("company", ""), it.get("title", ""), it.get("location", ""), it.get("apply_url", ""))
            if key in seen:
                continue
            seen.add(key)
            unique.append(it)
        return unique


# ── CLI ------------------------------------------------------------------------
# if __name__ == "__main__":
#     import argparse

#     parser = argparse.ArgumentParser(description="Discover jobs from ATS + email alerts (no scraping).")
#     parser.add_argument("--companies-file", type=str, default=COMPANIES_FILE, help="YAML with targets")
#     parser.add_argument("--out", type=str, default=DEFAULT_OUT, help="Output JSON path")
#     parser.add_argument("--no-email", action="store_true", help="Skip email alerts")
#     args = parser.parse_args()

#     if args.no_email:
#         os.environ.pop("WELLFOUND_ALERT_QUERY", None)

#     scout = SourcingScout(companies_file=args.companies_file)
#     jobs = scout.discover()
#     scout.save(jobs, out_path=args.out)
