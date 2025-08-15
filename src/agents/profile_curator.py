# src/agents/profile_curator_lx.py
# ------------------------------------------------------------------------------
# Profile Curator (LangExtract edition, updated)
# - Extracts structured profile JSON from a resume PDF using LangExtract.
# - Keeps your existing schema: name, summary, roles, projects, achievements, skills, links.
#
# Setup:
#   pip install langextract pymupdf
#   export LANGEXTRACT_API_KEY=...     # Gemini (recommended)  OR
#   export OPENAI_API_KEY=...          # OpenAI fallback
#
# Usage:
#   python -m src.agents.profile_curator_lx --pdf ./data/resume/Resume.pdf --out ./data/cache/profile.json
# ------------------------------------------------------------------------------

from __future__ import annotations
import os
import re
import json
import argparse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ---- LangExtract ----------------------------------------------------------------
import langextract as lx  # pip install langextract


# ---- Minimal PDF text extraction (spacing-aware via PyMuPDF) -------------------
def _pdf_to_text(path: str) -> str:
    """
    Use PyMuPDF to reconstruct words/lines with spacing. Good for resumes with odd spacing.
    """
    try:
        import fitz  # PyMuPDF
        lines: List[str] = []
        with fitz.open(path) as doc:
            for page in doc:
                words = page.get_text("words")  # (x0,y0,x1,y1,"w",block,line,wordno)
                if words:
                    words.sort(key=lambda w: (w[5], w[6], w[0]))
                    cur_b = words[0][5]
                    cur_l = words[0][6]
                    buf: List[str] = []
                    for x0, y0, x1, y1, w, b, ln, wn in words:
                        if b != cur_b or ln != cur_l:
                            if buf:
                                lines.append(" ".join(buf))
                                buf = []
                            if b != cur_b:
                                lines.append("")  # blank between blocks
                            cur_b, cur_l = b, ln
                        buf.append(w)
                    if buf:
                        lines.append(" ".join(buf))
                    lines.append("")  # page break
                else:
                    t = page.get_text("text") or ""
                    if t.strip():
                        lines.append(t)
                        lines.append("")
        txt = "\n".join(lines)
        return _post_clean(txt)
    except Exception as e:
        raise RuntimeError(f"PDF extraction failed for {path}: {e}")


def _post_clean(s: str) -> str:
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n\s*\n+", "\n\n", s)
    return s.strip()


# ---- Prompt + few-shot examples for resumes -----------------------------------
def _build_prompt_and_examples() -> tuple[str, List[lx.data.ExampleData]]:
    prompt = (
        "You are extracting a CANDIDATE PROFILE from a resume.\n"
        "Rules:\n"
        " - Use EXACT substrings from the resume for all fields (no paraphrasing).\n"
        " - If a field is missing, omit it.\n"
        " - Roles must include: org, title, dates_start, dates_end (or Present), location if present,\n"
        "   and up to 8 bullet strings found under that role (verbatim lines).\n"
        " - Projects: name, description (1–2 sentences from text), tools (list of exact tokens), link if present.\n"
        " - Skills: prefer explicit 'Skills/Technical Skills' section; categorize into programming_languages,\n"
        "   frameworks, cloud, tools, and soft. Use exact tokens from the resume.\n"
        " - Achievements: short bullet lines with metrics or awards; use the exact lines.\n"
        " - Links: collect distinct URLs in the resume.\n"
        "Return extractions of classes: name, summary, role, project, achievement, skills_block, link.\n"
        "Attributes per class:\n"
        " name{}; summary{};\n"
        " role{org, title, location, dates_start, dates_end, bullets[list]};\n"
        " project{name, description, tools[list], link};\n"
        " achievement{text};\n"
        " skills_block{programming_languages[list], frameworks[list], cloud[list], tools[list], soft[list]};\n"
        " link{url}.\n"
    )

    sample = (
        "ACME CORP — Software Engineer  Jan 2022 - Present  Bengaluru, India\n"
        "• Built REST APIs in Java Spring Boot and Python Flask handling 5M+ users.\n"
        "• Deployed on AWS EKS; automated CI/CD with Jenkins and Terraform.\n"
        "PROJECTS\n"
        "QuesGen — Flask, PyTorch. A Q&A generator for reading passages. https://example.com/quesgen\n"
        "SKILLS\n"
        "Languages: Java, Python, SQL | Frameworks: Spring Boot, Flask | Cloud: AWS (EKS) | Tools: Jenkins, Terraform\n"
        "Links: https://github.com/john, https://www.linkedin.com/in/john\n"
    )

    examples = [
        lx.data.ExampleData(
            text=sample,
            extractions=[
                lx.data.Extraction(extraction_class="name", extraction_text=""),  # not present in sample
                lx.data.Extraction(
                    extraction_class="role",
                    extraction_text="ACME CORP — Software Engineer  Jan 2022 - Present  Bengaluru, India",
                    attributes={
                        "org": "ACME CORP",
                        "title": "Software Engineer",
                        "location": "Bengaluru, India",
                        "dates_start": "Jan 2022",
                        "dates_end": "Present",
                        "bullets": [
                            "Built REST APIs in Java Spring Boot and Python Flask handling 5M+ users.",
                            "Deployed on AWS EKS; automated CI/CD with Jenkins and Terraform.",
                        ],
                    },
                ),
                lx.data.Extraction(
                    extraction_class="project",
                    extraction_text="QuesGen — Flask, PyTorch.",
                    attributes={
                        "name": "QuesGen",
                        "description": "A Q&A generator for reading passages.",
                        "tools": ["Flask", "PyTorch"],
                        "link": "https://example.com/quesgen",
                    },
                ),
                lx.data.Extraction(
                    extraction_class="skills_block",
                    extraction_text="Languages: Java, Python, SQL | Frameworks: Spring Boot, Flask | Cloud: AWS (EKS) | Tools: Jenkins, Terraform",
                    attributes={
                        "programming_languages": ["Java", "Python", "SQL"],
                        "frameworks": ["Spring Boot", "Flask"],
                        "cloud": ["AWS", "EKS"],
                        "tools": ["Jenkins", "Terraform"],
                        "soft": [],
                    },
                ),
                lx.data.Extraction(
                    extraction_class="link",
                    extraction_text="https://github.com/john",
                    attributes={"url": "https://github.com/john"},
                ),
            ],
        )
    ]
    return prompt, examples


# ---- Model selection -----------------------------------------------------------
def _select_model() -> dict:
    """
    Picks a provider based on available keys. Default = Gemini (LANGEXTRACT_API_KEY).
    Returns kwargs for lx.extract: model_id, api_key, fence_output, use_schema_constraints, etc.
    """
    openai_key = os.getenv("OPENAI_API_KEY")
    gemini_key = os.getenv("LANGEXTRACT_API_KEY")
    if gemini_key:
        return dict(model_id="gemini-2.5-flash", api_key=gemini_key, fence_output=False, use_schema_constraints=True)
    elif openai_key:
        # OpenAI typically wants fenced outputs; schema constraints disabled.
        return dict(model_id="gpt-4o", api_key=openai_key, fence_output=True, use_schema_constraints=False)
    else:
        # Local model via Ollama as last resort
        return dict(model_id="gemma2:2b", fence_output=False, use_schema_constraints=False, model_url="http://localhost:11434")


# ---- Post-processing: map LangExtract extractions -> your schema ---------------
def _pretty_cap(s: str) -> str:
    mapping = {
        "aws": "AWS",
        "gcp": "GCP",
        "oci": "OCI",
        "sql": "SQL",
        "dbt": "dbt",
        "vue": "Vue",
        "react": "React",
        "angular": "Angular",
        ".net": ".NET",
        ".net core": ".NET Core",
        "node.js": "Node.js",
        "next.js": "Next.js",
        "bigquery": "BigQuery",
        "pub/sub": "Pub/Sub",
        "vertex ai": "Vertex AI",
        "ec2": "EC2",
        "s3": "S3",
        "kubernetes": "Kubernetes",
        "docker": "Docker",
        "terraform": "Terraform",
        "airflow": "Airflow",
        "kafka": "Kafka",
        "spark": "Spark",
        "pytorch": "PyTorch",
        "tensorflow": "TensorFlow",
        "eks": "EKS",
        "opensearch": "OpenSearch",
        "route 53": "Route 53",
        "step functions": "Step Functions",
        "mongodb": "MongoDB",
        "faiss index": "FAISS Index",
    }
    return mapping.get(s.lower(), s.title())


def _to_profile_json(extractions: List[Dict[str, Any]], source_files: List[str]) -> Dict[str, Any]:
    name = None
    summary = None
    roles: List[Dict[str, Any]] = []
    projects: List[Dict[str, Any]] = []
    achievements: List[Dict[str, Any]] = []
    links: List[str] = []
    skills_union = {
        "programming_languages": set(),
        "frameworks": set(),
        "cloud": set(),
        "tools": set(),
        "soft": set(),
    }

    for ex in extractions:
        klass = ex.get("extraction_class")
        attrs = ex.get("attributes") or {}
        txt = (ex.get("extraction_text") or "").strip()

        if klass == "name" and txt:
            name = txt

        elif klass == "summary" and txt:
            summary = summary or txt

        elif klass == "role":
            roles.append(
                {
                    "title": attrs.get("title") or None,
                    "org": attrs.get("org") or None,
                    "location": attrs.get("location") or None,
                    "dates": (
                        {
                            "start": attrs.get("dates_start") or None,
                            "end": attrs.get("dates_end") or None,
                        }
                        if (attrs.get("dates_start") or attrs.get("dates_end"))
                        else None
                    ),
                    "bullets": [
                        b for b in (attrs.get("bullets") or []) if isinstance(b, str) and b.strip()
                    ][:8],
                }
            )

        elif klass == "project":
            projects.append(
                {
                    "name": attrs.get("name") or txt or None,
                    "description": attrs.get("description") or None,
                    "tools": [
                        t
                        for t in (attrs.get("tools") or [])
                        if isinstance(t, str) and t.strip()
                    ][:12],
                    "link": attrs.get("link") or None,
                }
            )

        elif klass == "achievement":
            if txt:
                achievements.append({"text": txt})

        elif klass == "skills_block":
            for k in list(skills_union.keys()):
                for t in attrs.get(k, []) or []:
                    if isinstance(t, str) and t.strip():
                        skills_union[k].add(_pretty_cap(t.strip()))

        elif klass == "link":
            url = attrs.get("url") or txt
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                links.append(url)

    # Compose skills object + "hard" union like your older agent
    skills = {
        "programming_languages": sorted(list(skills_union["programming_languages"])),
        "frameworks": sorted(list(skills_union["frameworks"])),
        "cloud": sorted(list(skills_union["cloud"])),
        "tools": sorted(list(skills_union["tools"])),
        "soft": sorted(list(skills_union["soft"])),
    }
    hard_union = set().union(
        *[set(skills[k]) for k in ("programming_languages", "frameworks", "cloud", "tools")]
    )
    skills["hard"] = sorted(list(hard_union))

    profile = {
        "name": name,
        "summary": summary,
        "roles": roles[:20],
        "projects": projects[:12],
        "achievements": achievements[:20],
        "skills": skills,
        "links": sorted(list(dict.fromkeys(links)))[:10],
        "hash": None,
        "source_files": source_files,
    }
    return profile


# ---- Robust extraction → JSONL → schema mapping -------------------------------
def _extract_extractions_from_result(
    annotated: Any, out_path: Path
) -> Tuple[List[Dict[str, Any]], str]:
    """
    Attempts (in order):
      1) Save annotated doc to JSONL via lx.io.save_annotated_documents, read it back.
      2) Fallback to possible older API names.
      3) As a last resort, introspect attributes on the annotated object.
    Returns: (extractions_list, source_text)
    """
    out_dir = out_path.parent
    jsonl_path = out_path.with_suffix(".jsonl")

    # 1) Preferred: save JSONL via official IO util
    try:
        lx.io.save_annotated_documents(
            [annotated],
            output_name=jsonl_path.name,
            output_dir=str(out_dir),
        )
        with open(jsonl_path, "r", encoding="utf-8") as f:
            bundle = json.loads(f.readline())
        extractions = bundle.get("extractions") or []
        text = bundle.get("text") or ""
        return extractions, text
    except AttributeError:
        # 2) API variant fallbacks
        try:
            lx.io.save_documents(
                [annotated],
                output_name=jsonl_path.name,
                output_dir=str(out_dir),
            )
            with open(jsonl_path, "r", encoding="utf-8") as f:
                bundle = json.loads(f.readline())
            extractions = bundle.get("extractions") or []
            text = bundle.get("text") or ""
            return extractions, text
        except Exception:
            pass
    except Exception:
        # Continue to introspection fallback
        pass

    # 3) Introspection, best-effort (no disk)
    # Expect fields like: .extractions (list), .text (string) or similar
    try:
        cand = getattr(annotated, "extractions", None)
        txt = getattr(annotated, "text", "") or ""
        if cand and isinstance(cand, list):
            # Normalize objects → dicts
            out: List[Dict[str, Any]] = []
            for ex in cand:
                if isinstance(ex, dict):
                    out.append(ex)
                else:
                    d = {
                        "extraction_class": getattr(ex, "extraction_class", None),
                        "extraction_text": getattr(ex, "extraction_text", None),
                        "attributes": getattr(ex, "attributes", None),
                    }
                    out.append(d)
            return out, txt
    except Exception:
        pass

    raise RuntimeError(
        "Unable to serialize LangExtract annotated document; upgrade langextract or enable IO utilities."
    )


# ---- Main entrypoint -----------------------------------------------------------
def curate_with_langextract(pdf_path: str, out_path: str, temperature: float = 0.4) -> Dict[str, Any]:
    if not os.path.exists(pdf_path):
        raise FileNotFoundError(pdf_path)

    text = _pdf_to_text(pdf_path)
    prompt, examples = _build_prompt_and_examples()
    provider = _select_model()

    annotated = lx.extract(
        text_or_documents=text,
        prompt_description=prompt,
        examples=examples,
        temperature=temperature,
        max_char_buffer=1000,
        extraction_passes=2,
        **provider,
    )

    # Get extractions in a version-tolerant way (JSONL or introspection)
    extractions, _ = _extract_extractions_from_result(annotated, Path(out_path))

    profile = _to_profile_json(extractions, [pdf_path])

    # Write final profile JSON
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    return profile


# ---- CLI -----------------------------------------------------------------------
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Extract profile JSON from a resume PDF using LangExtract."
    )
    parser.add_argument(
        "--pdf", required=True, help="Path to resume PDF (e.g., ./data/resume/Resume.pdf)"
    )
    parser.add_argument(
        "--out", default="./data/cache/profile.json", help="Output JSON path"
    )
    parser.add_argument(
        "--temp", type=float, default=0.4, help="LLM temperature"
    )
    args = parser.parse_args()

    prof = curate_with_langextract(args.pdf, args.out, temperature=args.temp)
    print(json.dumps(prof, indent=2, ensure_ascii=False))
