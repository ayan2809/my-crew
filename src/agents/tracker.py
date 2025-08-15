# src/tracker/tracker.py
# -----------------------------------------------------------------------------
# SQLite-backed application tracker for the Job AutoPilot crew.
#
# Responsibilities:
# - Initialize schema
# - Idempotent upsert of application rows (dedupe by job_hash)
# - Simple querying for agents/analytics
# - Convenience helpers: funnel stats, recent rows
#
# Env:
#   SQLITE_PATH (default: ./data/tracker.db)
#
# Typical usage:
#   from src.tracker.tracker import upsert_application, query, get_funnel
#
#   upsert_application({
#       "ts": "2025-08-15T12:34:56Z",
#       "company": "Acme",
#       "title": "Senior Data Engineer",
#       "location": "Bengaluru, India",
#       "source": "greenhouse",
#       "apply_url": "https://boards.greenhouse.io/acme/jobs/123",
#       "status": "staged",  # staged|submitted|blocked
#       "reason": "",
#       "fit_score": 78
#   })
#
#   rows = query("SELECT * FROM applications ORDER BY ts DESC LIMIT 10")
#   funnel = get_funnel(days=30)
# -----------------------------------------------------------------------------

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

# ── Lightweight logger ---------------------------------------------------------
try:
    from src.core.logging import get_logger  # optional if you added it
except Exception:
    import logging

    def get_logger(name: str):
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
        return logging.getLogger(name)

LOG = get_logger("tracker")

# ── Config ---------------------------------------------------------------------
SQLITE_PATH = os.getenv("SQLITE_PATH", "./data/tracker.db")
_os_lock = threading.Lock()


# ── Internal helpers -----------------------------------------------------------
def _ensure_dir(path: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    if d and not os.path.exists(d):
        os.makedirs(d, exist_ok=True)


def _connect(path: str | None = None) -> sqlite3.Connection:
    db = path or SQLITE_PATH
    _ensure_dir(db)
    conn = sqlite3.connect(db, timeout=30, isolation_level=None)  # autocommit
    conn.row_factory = sqlite3.Row
    with conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS applications (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                ts              TEXT NOT NULL,
                company         TEXT NOT NULL,
                title           TEXT NOT NULL,
                location        TEXT,
                source          TEXT,
                apply_url       TEXT,
                status          TEXT NOT NULL CHECK(status IN ('staged','submitted','blocked')),
                reason          TEXT,
                fit_score       INTEGER,
                job_hash        TEXT NOT NULL,
                extras_json     TEXT,
                UNIQUE(job_hash)
            );
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_apps_ts ON applications(ts);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_apps_company_title ON applications(company, title);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_apps_status ON applications(status);"
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm_str(x: Optional[str]) -> str:
    return (x or "").strip().lower()


def _compute_job_hash(
    company: str,
    title: str,
    location: Optional[str],
    apply_url: Optional[str],
) -> str:
    """
    Stable dedupe key. Prefer (company,title,location) and include apply_url
    as salt to avoid collisions for similarly named roles at different URLs.
    """
    base = "|".join(
        [
            _norm_str(company),
            _norm_str(title),
            _norm_str(location or ""),
            _norm_str(apply_url or ""),
        ]
    )
    return hashlib.sha1(base.encode("utf-8")).hexdigest()


# Status precedence: never downgrade from submitted -> staged, etc.
_STATUS_RANK = {"blocked": 0, "staged": 1, "submitted": 2}


def _choose_status(existing: str, incoming: str) -> str:
    if _STATUS_RANK.get(incoming, -1) >= _STATUS_RANK.get(existing, -1):
        return incoming
    return existing


# ── Public API -----------------------------------------------------------------
def upsert_application(
    row: Dict[str, Any],
    sqlite_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Idempotent write of an application row. Deduped by job_hash.
    Returns dict with action: 'inserted'|'updated' and the stored row.
    Required keys in `row`: company, title, status.
    Optional: ts (ISO8601), location, source, apply_url, reason, fit_score, extras (dict)
    """
    company = row.get("company")
    title = row.get("title")
    status = row.get("status")
    if not company or not title or status not in _STATUS_RANK:
        raise ValueError("row must include company, title, and status in {'staged','submitted','blocked'}")

    ts = row.get("ts") or _now_iso()
    location = row.get("location")
    source = row.get("source")
    apply_url = row.get("apply_url")
    reason = row.get("reason") or ""
    fit_score = row.get("fit_score")
    extras = row.get("extras") or {}

    job_hash = row.get("job_hash") or _compute_job_hash(company, title, location, apply_url)
    extras_json = json.dumps(extras, ensure_ascii=False) if isinstance(extras, dict) else (extras or None)

    with _os_lock:
        conn = _connect(sqlite_path)
        _init_schema(conn)
        cur = conn.cursor()

        # Try fetch existing
        cur.execute("SELECT * FROM applications WHERE job_hash = ?", (job_hash,))
        existing = cur.fetchone()

        if existing:
            # Merge: keep the most advanced status and update fields if we got something new
            new_status = _choose_status(existing["status"], status)
            new_ts = ts if _iso_newer(ts, existing["ts"]) else existing["ts"]
            new_reason = reason or existing["reason"]
            new_fit = fit_score if fit_score is not None else existing["fit_score"]
            new_source = source or existing["source"]
            new_apply_url = apply_url or existing["apply_url"]
            new_location = location or existing["location"]
            new_company = company or existing["company"]
            new_title = title or existing["title"]
            new_extras_json = extras_json or existing["extras_json"]

            with conn:
                cur.execute(
                    """
                    UPDATE applications
                       SET ts=?, company=?, title=?, location=?, source=?,
                           apply_url=?, status=?, reason=?, fit_score=?, extras_json=?
                     WHERE job_hash=?
                    """,
                    (
                        new_ts,
                        new_company,
                        new_title,
                        new_location,
                        new_source,
                        new_apply_url,
                        new_status,
                        new_reason,
                        new_fit,
                        new_extras_json,
                        job_hash,
                    ),
                )
            out = _row_to_dict(_get_by_hash(conn, job_hash))
            out["action"] = "updated"
            return out

        # Insert new
        with conn:
            cur.execute(
                """
                INSERT INTO applications
                    (ts, company, title, location, source, apply_url, status, reason, fit_score, job_hash, extras_json)
                VALUES (?,  ?,       ?,     ?,        ?,      ?,         ?,      ?,      ?,         ?,        ?)
                """,
                (
                    ts,
                    company,
                    title,
                    location,
                    source,
                    apply_url,
                    status,
                    reason,
                    fit_score,
                    job_hash,
                    extras_json,
                ),
            )
        out = _row_to_dict(_get_by_hash(conn, job_hash))
        out["action"] = "inserted"
        return out


def bulk_upsert(
    rows: Iterable[Dict[str, Any]],
    sqlite_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for r in rows:
        try:
            results.append(upsert_application(r, sqlite_path=sqlite_path))
        except Exception as e:
            LOG.warning("bulk_upsert skipped row (%s %s): %s", r.get("company"), r.get("title"), e)
    return results


def query(
    sql: str,
    params: Optional[Union[Tuple[Any, ...], Dict[str, Any]]] = None,
    sqlite_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Run a read-only query. Returns list of dicts.
    """
    if not isinstance(sql, str) or not sql.strip().lower().startswith(("select", "with")):
        raise ValueError("query() only allows SELECT/CTE statements")
    with _os_lock:
        conn = _connect(sqlite_path)
        _init_schema(conn)
        cur = conn.cursor()
        cur.execute(sql, params or ())
        rows = [dict(r) for r in cur.fetchall()]
        return rows


def get_recent(
    days: int = 30,
    sqlite_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Return recent rows in descending time order.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    return query(
        "SELECT * FROM applications WHERE ts >= ? ORDER BY ts DESC",
        (cutoff,),
        sqlite_path=sqlite_path,
    )


def get_funnel(
    days: int = 30,
    sqlite_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Basic funnel stats for the last N days.
    Returns:
      {
        "total": int,
        "by_status": {"staged": n, "submitted": n, "blocked": n},
        "by_source": [{"source":"greenhouse","count":n}, ...],
        "by_fit_band": [{"band":"60-69","count":n}, ...]
      }
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    with _os_lock:
        conn = _connect(sqlite_path)
        _init_schema(conn)
        cur = conn.cursor()

        # totals
        cur.execute("SELECT COUNT(*) AS c FROM applications WHERE ts >= ?", (cutoff,))
        total = cur.fetchone()["c"]

        # by status
        cur.execute(
            """
            SELECT status, COUNT(*) AS c
              FROM applications
             WHERE ts >= ?
          GROUP BY status
            """,
            (cutoff,),
        )
        by_status = {r["status"]: r["c"] for r in cur.fetchall()}

        # by source
        cur.execute(
            """
            SELECT COALESCE(source,'unknown') AS source, COUNT(*) AS c
              FROM applications
             WHERE ts >= ?
          GROUP BY source
          ORDER BY c DESC
            """,
            (cutoff,),
        )
        by_source = [dict(r) for r in cur.fetchall()]

        # by fit band
        cur.execute(
            """
            SELECT
              CASE
                WHEN fit_score IS NULL THEN 'unknown'
                WHEN fit_score < 60 THEN '<60'
                WHEN fit_score BETWEEN 60 AND 69 THEN '60-69'
                WHEN fit_score BETWEEN 70 AND 79 THEN '70-79'
                ELSE '80+'
              END AS band,
              COUNT(*) AS c
            FROM applications
            WHERE ts >= ?
            GROUP BY band
            ORDER BY
              CASE band
                WHEN '<60' THEN 0
                WHEN '60-69' THEN 1
                WHEN '70-79' THEN 2
                WHEN '80+' THEN 3
                ELSE 4
              END
            """,
            (cutoff,),
        )
        by_fit_band = [dict(r) for r in cur.fetchall()]

    return {
        "total": total,
        "by_status": {k: int(v) for k, v in by_status.items()},
        "by_source": [{"source": r["source"], "count": int(r["c"])} for r in by_source],
        "by_fit_band": [{"band": r["band"], "count": int(r["c"])} for r in by_fit_band],
    }


# ── Private helpers ------------------------------------------------------------
def _get_by_hash(conn: sqlite3.Connection, job_hash: str) -> sqlite3.Row:
    cur = conn.cursor()
    cur.execute("SELECT * FROM applications WHERE job_hash = ?", (job_hash,))
    row = cur.fetchone()
    if not row:
        raise RuntimeError("row disappeared after write")
    return row


def _iso_newer(a: str, b: str) -> bool:
    # Compare two ISO8601 strings; return True if a > b (handles timezone)
    def parse(x: str) -> datetime:
        try:
            return datetime.fromisoformat(x.replace("Z", "+00:00"))
        except Exception:
            return datetime.min.replace(tzinfo=timezone.utc)

    return parse(a) > parse(b)


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    # Normalize ints
    if "fit_score" in d and d["fit_score"] is not None:
        try:
            d["fit_score"] = int(d["fit_score"])
        except Exception:
            pass
    # Expand extras_json
    if d.get("extras_json"):
        try:
            d["extras"] = json.loads(d["extras_json"])
        except Exception:
            d["extras"] = {}
    d.pop("extras_json", None)
    return d


# ── If run as a script: small self-test ----------------------------------------
# if __name__ == "__main__":
#     import random
#     import string

#     def rnd(n=5):  # random suffix to avoid collisions during quick tests
#         return "".join(random.choice(string.ascii_lowercase) for _ in range(n))

#     LOG.info("Using DB: %s", SQLITE_PATH)
#     r1 = upsert_application(
#         {
#             "company": "Acme",
#             "title": f"Backend Engineer {rnd()}",
#             "location": "Remote",
#             "source": "greenhouse",
#             "apply_url": "https://boards.greenhouse.io/acme/jobs/123",
#             "status": "staged",
#             "fit_score": 72,
#             "reason": "",
#             "ts": _now_iso(),
#             "extras": {"note": "first write"},
#         }
#     )
#     print("UPSERT #1:", json.dumps(r1, indent=2))

#     # Update to submitted
#     r2 = upsert_application(
#         {
#             "company": r1["company"],
#             "title": r1["title"],
#             "location": r1["location"],
#             "apply_url": r1["apply_url"],
#             "status": "submitted",
#             "reason": "form submitted",
#             "fit_score": 74,
#         }
#     )
#     print("UPSERT #2:", json.dumps(r2, indent=2))

#     print("RECENT:", len(get_recent(7)))
#     print("FUNNEL:", json.dumps(get_funnel(30), indent=2))
