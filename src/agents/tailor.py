# src/agents/tailor.py
# ------------------------------------------------------------------------------
# Tailoring Specialist: generates ATS-ready resume bullets and a short cover note
# using ONLY evidence from the candidate profile (and retrieval snippets) and the
# parsed JD. Prompts live under configs/prompts/{tailor_bullets.md,tailor_cover.md}.
#
# Usage (example):
#   agent = TailorAgent()
#   packets = agent.tailor_for_shortlist(shortlist_jobs, profile_dict)
#   # packets -> List[{"job": {...}, "bullets": [...], "cover": {...}}]
# ------------------------------------------------------------------------------

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

# ── Optional local helpers; adjust imports to your project layout ──────────────
try:
    from src.core.logging import get_logger  # your structured logger (recommended)
except Exception:  # fallback to stdlib logging
    import logging

    def get_logger(name: str):
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
        return logging.getLogger(name)

try:
    # Simple vector retrieval helper you wrote in src/tools/vector_store.py
    from src.tools.vector_store import query as vector_query
except Exception:
    # Fallback no-op retrieval
    def vector_query(text: str, top_k: int = 8, index_dir: Optional[str] = None) -> List[Dict[str, Any]]:
        return []

# OpenAI client (CrewAI will also work, but this allows direct calls when needed)
try:
    from openai import OpenAI
except Exception:
    OpenAI = None  # type: ignore

LOG = get_logger("tailor.agent")


# ───────────────────────────────────────────────────────────────────────────────
# Config
# ───────────────────────────────────────────────────────────────────────────────
def _env(name: str, default: Optional[str] = None) -> str:
    v = os.getenv(name, default)
    if v is None:
        raise RuntimeError(f"Missing required env var: {name}")
    return v


MODEL_NAME = os.getenv("MODEL_NAME", "gpt-4o-mini")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
TAILOR_TEMP = float(os.getenv("TAILOR_TEMPERATURE", "0.5"))
TOP_P = float(os.getenv("TAILOR_TOP_P", "0.9"))
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "4000"))
VECTOR_DIR = os.getenv("VECTOR_DIR", "./data/embeddings")
PROMPTS_DIR = os.getenv("PROMPTS_DIR", "configs/prompts")
RETRIEVAL_K = int(os.getenv("TAILOR_RETRIEVAL_K", "8"))

BULLETS_PROMPT_PATH = os.path.join(PROMPTS_DIR, "tailor_bullets.md")
COVER_PROMPT_PATH = os.path.join(PROMPTS_DIR, "tailor_cover.md")


# ───────────────────────────────────────────────────────────────────────────────
# Types (lightweight)
# ───────────────────────────────────────────────────────────────────────────────
@dataclass
class TailoredPacket:
    job: Dict[str, Any]                 # Parsed JD object (from jd_parser)
    bullets: List[str]                  # 4–6 bullets
    cover: Dict[str, str]               # {"subject": str, "cover_note": str}


# ───────────────────────────────────────────────────────────────────────────────
# Utilities
# ───────────────────────────────────────────────────────────────────────────────
def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _compact_ws(s: str) -> str:
    return re.sub(r"[ \t]+", " ", s).strip()


def _extract_json(text: str) -> Any:
    """
    Robustly extract the first JSON object or array from LLM output.
    """
    # Normalize smart quotes
    t = (
        text.replace("“", '"')
        .replace("”", '"')
        .replace("‘", "'")
        .replace("’", "'")
    )
    # Try direct parse
    try:
        return json.loads(t)
    except Exception:
        pass

    # Find the outermost JSON object/array
    start_candidates = [m.start() for m in re.finditer(r"[\{\[]", t)]
    for start in start_candidates:
        for end in range(len(t), start, -1):
            chunk = t[start:end]
            if not (chunk.startswith("{") or chunk.startswith("[")):
                continue
            if not (chunk.endswith("}") or chunk.endswith("]")):
                continue
            try:
                return json.loads(chunk)
            except Exception:
                continue
    raise ValueError("Failed to parse JSON from model output")


def _validate_bullets(bullets: List[str]) -> List[str]:
    # Keep 4–6 bullets, each ~16–28 words, simple ASCII
    cleaned: List[str] = []
    for b in bullets:
        b = _compact_ws(b)
        b = b.replace("•", "-").replace("·", "-")
        # remove trailing periods
        if b.endswith("."):
            b = b[:-1]
        # shrink overly long bullets softly
        words = b.split()
        if len(words) > 34:  # hard cap to avoid rambling
            b = " ".join(words[:34])
        cleaned.append(b)
    # constrain count
    if len(cleaned) > 6:
        cleaned = cleaned[:6]
    return cleaned


def _llm_chat(
    system_prompt: str,
    user_payload: Dict[str, Any],
    model: str = MODEL_NAME,
    temperature: float = TAILOR_TEMP,
    top_p: float = TOP_P,
    max_tokens: int = MAX_TOKENS,
    retries: int = 3,
    backoff: float = 1.5,
) -> Any:
    """
    Minimal OpenAI chat wrapper with retry + JSON extraction.
    """
    if OpenAI is None:
        raise RuntimeError(
            "openai package not installed. `pip install openai` or use CrewAI runtime."
        )
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is empty; set it in .env")

    client = OpenAI(api_key=OPENAI_API_KEY)
    last_err: Optional[Exception] = None

    for attempt in range(retries):
        try:
            resp = client.chat.completions.create(
                model=model,
                temperature=temperature,
                top_p=top_p,
                max_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
                ],
                response_format={"type": "text"},  # model will still return text we parse as JSON
            )
            txt = resp.choices[0].message.content or ""
            return _extract_json(txt)
        except Exception as e:  # broad on purpose for robustness
            last_err = e
            sleep_s = (backoff ** attempt)
            LOG.warning("LLM call failed (attempt %d/%d): %s", attempt + 1, retries, e)
            time.sleep(sleep_s)

    raise RuntimeError(f"LLM call failed after {retries} attempts: {last_err}")


def _build_context(job: Dict[str, Any], profile: Dict[str, Any], retrieval: List[Dict[str, Any]]) -> Dict[str, Any]:
    # Keep context compact—LLMs perform better with focused inputs
    ctx: Dict[str, Any] = {
        "job": {
            "title": job.get("title"),
            "company": job.get("company"),
            "location_norm": job.get("location_norm"),
            "seniority": job.get("seniority"),
            "work_mode": job.get("work_mode"),
            "must_haves": job.get("must_haves", []),
            "nice_to_haves": job.get("nice_to_haves", []),
            "responsibilities": job.get("responsibilities", []),
            "skills": job.get("skills", {}),
            "domain_industry": job.get("domain_industry", []),
        },
        "profile": {
            "name": profile.get("name"),
            "summary": profile.get("summary"),
            "roles": profile.get("roles", []),
            "projects": profile.get("projects", []),
            "achievements": profile.get("achievements", []),
            "skills": profile.get("skills", {}),
            "links": profile.get("links", []),
        },
        "retrieval": [{"text": r.get("text"), "score": r.get("score")} for r in retrieval][:RETRIEVAL_K],
    }
    return ctx


# ───────────────────────────────────────────────────────────────────────────────
# Tailor Agent
# ───────────────────────────────────────────────────────────────────────────────
class TailorAgent:
    """
    Generates tailored resume bullets and cover notes per job.
    Conforms to the prompt contracts in:
      - configs/prompts/tailor_bullets.md
      - configs/prompts/tailor_cover.md
    """

    def __init__(
        self,
        model: str = MODEL_NAME,
        temperature: float = TAILOR_TEMP,
        top_p: float = TOP_P,
        max_tokens: int = MAX_TOKENS,
        bullets_prompt_path: str = BULLETS_PROMPT_PATH,
        cover_prompt_path: str = COVER_PROMPT_PATH,
        vector_index_dir: str = VECTOR_DIR,
        retrieval_k: int = RETRIEVAL_K,
    ) -> None:
        self.model = model
        self.temperature = temperature
        self.top_p = top_p
        self.max_tokens = max_tokens
        self.bullets_prompt = _read(bullets_prompt_path)
        self.cover_prompt = _read(cover_prompt_path)
        self.vector_index_dir = vector_index_dir
        self.retrieval_k = retrieval_k

    # Public API ---------------------------------------------------------------

    def tailor_for_shortlist(
        self, jobs_shortlist: List[Dict[str, Any]], profile: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        """
        Given shortlisted jobs and the canonical profile, return tailored packets:
        [{"job": job, "bullets": [...], "cover": {"subject":..., "cover_note":...}}, ...]
        """
        packets: List[Dict[str, Any]] = []
        for job in jobs_shortlist:
            try:
                packets.append(self._tailor_single(job, profile))
            except Exception as e:
                LOG.error("Tailor failed for %s @ %s: %s", job.get("title"), job.get("company"), e)
        return packets

    # Internals ----------------------------------------------------------------

    def _tailor_single(self, job: Dict[str, Any], profile: Dict[str, Any]) -> Dict[str, Any]:
        retrieval = self._retrieve_evidence(job, profile)
        ctx = _build_context(job, profile, retrieval)

        bullets_obj = self._gen_bullets(ctx)
        bullets = _validate_bullets(bullets_obj.get("bullets", []))
        if len(bullets) < 4:
            LOG.warning("Received fewer than 4 bullets; job=%s", job.get("title"))

        cover_obj = self._gen_cover(ctx)

        return {
            "job": job,
            "bullets": bullets,
            "cover": {
                "subject": _compact_ws(cover_obj.get("subject", ""))[:78],
                "cover_note": _compact_ws(cover_obj.get("cover_note", "")),
            },
        }

    def _retrieve_evidence(self, job: Dict[str, Any], profile: Dict[str, Any]) -> List[Dict[str, Any]]:
        # Build a focused query from the JD must-haves & responsibilities
        musts = " ".join(job.get("must_haves", [])[:6])
        resp = " ".join(job.get("responsibilities", [])[:6])
        query_text = f"{job.get('title','')} {musts} {resp}".strip()
        if not query_text:
            query_text = job.get("title", "") or "default"
        try:
            return vector_query(query_text, top_k=self.retrieval_k, index_dir=self.vector_index_dir) or []
        except Exception as e:
            LOG.warning("vector_query failed: %s", e)
            return []

    def _gen_bullets(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        """
        Calls the bullets prompt and returns parsed JSON: {"bullets": [...]}
        """
        return _llm_chat(
            system_prompt=self.bullets_prompt,
            user_payload=ctx,
            model=self.model,
            temperature=self.temperature,  # 0.5 by default (from .env)
            top_p=self.top_p,
            max_tokens=min(self.max_tokens, 1200),
        )

    def _gen_cover(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        """
        Calls the cover-note prompt and returns parsed JSON:
          {"subject": "...", "cover_note":"..."}
        """
        # Slightly lower creativity for cover to keep it crisp & safe
        temp_cover = min(self.temperature, 0.5)
        return _llm_chat(
            system_prompt=self.cover_prompt,
            user_payload=ctx,
            model=self.model,
            temperature=temp_cover,
            top_p=self.top_p,
            max_tokens=min(self.max_tokens, 900),
        )


# # ───────────────────────────────────────────────────────────────────────────────
# # CLI helper (optional)
# # ───────────────────────────────────────────────────────────────────────────────
# if __name__ == "__main__":
#     import argparse
#     import sys

#     parser = argparse.ArgumentParser(description="Tailor resume bullets + cover note.")
#     parser.add_argument("--job", type=str, required=True, help="Path to a parsed JD JSON file")
#     parser.add_argument("--profile", type=str, required=True, help="Path to canonical profile JSON")
#     parser.add_argument("--out", type=str, default="data/cache/tailored_packets.json")
#     args = parser.parse_args()

#     with open(args.job, "r", encoding="utf-8") as fh:
#         jobs = json.load(fh)
#         if isinstance(jobs, dict):
#             jobs = [jobs]

#     with open(args.profile, "r", encoding="utf-8") as fh:
#         profile = json.load(fh)

#     agent = TailorAgent()
#     packets = agent.tailor_for_shortlist(jobs, profile)

#     os.makedirs(os.path.dirname(args.out), exist_ok=True)
#     with open(args.out, "w", encoding="utf-8") as fh:
#         json.dump(packets, fh, ensure_ascii=False, indent=2)

#     print(f"Wrote {len(packets)} packets → {args.out}")
