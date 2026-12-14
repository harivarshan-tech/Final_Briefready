"""BriefReady FastAPI Backend — Harivarshan (AI + Quote Gate) & Tejaswini (PostgreSQL & Sessions)."""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
SCHEMA_PATH = BASE_DIR / "infra" / "schema.sql"
LOCAL_SQLITE_PATH = Path(__file__).resolve().parent / "briefready_local.db"

# Load .env if python-dotenv is installed
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]

ACCOUNTS: Dict[str, Dict[str, str]] = {
    "sanjay@briefready.dev": {
        "pass": "builder123",
        "role": "doer",
        "name": "Sanjay (Job Doer)",
    },
    "client@startup.in": {
        "pass": "client123",
        "role": "giver",
        "name": "Client (Job Giver)",
    },
}

VAGUE_LEXICON: List[Tuple[str, str]] = [
    ("modern", "Subjective visual style — needs 2–3 reference sites."),
    ("quickly", "Unbounded timeline — needs an exact launch date."),
    ("asap", "Urgency without a hard date causes delivery mismatch."),
    ("simple", "Unclear feature depth — needs explicit page/feature list."),
    ("clean", "Subjective design preference — clarify layout style."),
    ("fast", "Unclear whether delivery speed or page performance."),
    ("basic", "Needs explicit list of must-have features."),
    ("nice", "Subjective quality term — define acceptance criteria."),
    ("soon", "Vague deadline — confirm target calendar date."),
    ("affordable", "Unclear budget ceiling — confirm range in ₹ INR."),
    ("professional", "Subjective aesthetic — clarify brand guidelines & tone."),
    ("user-friendly", "Needs specific UX/accessibility acceptance criteria."),
]

GEMINI_RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "brief": {
            "type": "OBJECT",
            "properties": {
                "overview": {"type": "STRING"},
                "pages": {"type": "STRING"},
                "features": {"type": "STRING"},
                "contentOwner": {"type": "STRING"},
                "deadline": {"type": "STRING"},
                "budget": {"type": "STRING"},
                "definitionOfDone": {"type": "STRING"},
            },
            "required": [
                "overview",
                "pages",
                "features",
                "contentOwner",
                "deadline",
                "budget",
                "definitionOfDone",
            ],
        },
        "confirmed_claims": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "category": {"type": "STRING"},
                    "text": {"type": "STRING"},
                    "verbatim_quote": {"type": "STRING"},
                    "reason": {"type": "STRING"},
                },
                "required": ["category", "text", "verbatim_quote", "reason"],
            },
        },
        "vague_claims": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "text": {"type": "STRING"},
                    "verbatim_quote": {"type": "STRING"},
                    "reason": {"type": "STRING"},
                },
                "required": ["text", "verbatim_quote", "reason"],
            },
        },
        "checklist": {
            "type": "ARRAY",
            "items": {"type": "STRING"},
        },
        "questions": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "priority": {"type": "STRING"},
                    "field": {"type": "STRING"},
                    "text": {"type": "STRING"},
                },
                "required": ["priority", "field", "text"],
            },
        },
    },
    "required": ["brief", "confirmed_claims", "vague_claims", "checklist", "questions"],
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_share_slug() -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "br-" + "".join(secrets.choice(alphabet) for _ in range(7))


# ---------------------------------------------------------------------------
# Deterministic Regex PII Scrubber
# ---------------------------------------------------------------------------
def scrub_pii(raw_text: str, ephemeral_mode: bool = True) -> Tuple[str, int]:
    """Deterministically redact personal emails and phone numbers before LLM/storage."""
    cleaned = raw_text.strip()
    if not ephemeral_mode:
        return cleaned, 0

    pii_count = 0

    def _replace_email(_m: re.Match) -> str:
        nonlocal pii_count
        pii_count += 1
        return f"[PROTECTED_EMAIL_{pii_count}]"

    def _replace_phone(_m: re.Match) -> str:
        nonlocal pii_count
        pii_count += 1
        return f"[PROTECTED_PHONE_{pii_count}]"

    cleaned = re.sub(
        r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}",
        _replace_email,
        cleaned,
    )
    cleaned = re.sub(
        r"(\+?\d[\d\s-]{8,14}\d)",
        _replace_phone,
        cleaned,
    )
    return cleaned, pii_count


# ---------------------------------------------------------------------------
# Programmatic Quote Verification Gate
# ---------------------------------------------------------------------------
def _normalize_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def find_quote_offset(source_text: str, quote: str) -> Optional[Tuple[int, int]]:
    """Return exact (start, end) character offsets if quote exists verbatim in source_text."""
    q = (quote or "").strip()
    if not q or len(q) < 2:
        return None
    idx = source_text.lower().find(q.lower())
    if idx != -1:
        return idx, idx + len(q)

    # Whitespace-tolerant regex check over original source_text
    tokens = [re.escape(part) for part in q.split()]
    if not tokens:
        return None
    pattern = r"\s+".join(tokens)
    m = re.search(pattern, source_text, re.IGNORECASE)
    if m:
        return m.start(), m.end()
    return None


def deterministic_multi_paragraph_extract(source_text: str) -> Dict[str, Any]:
    """Fallback multi-paragraph & bullet extractor when GEMINI_API_KEY is not configured."""
    confirmed_claims: List[Dict[str, str]] = []
    vague_claims: List[Dict[str, str]] = []

    site_match = re.search(
        r"(build|create|need|design|develop|want)\s+(?:an?\s+)?([a-z0-9-\s]{0,36}?(?:website|web\s*app(?:lication)?|online\s*store|e-?commerce\s*store|store|landing\s*page|portal|dashboard|mobile\s*app|app))",
        source_text,
        re.IGNORECASE,
    )
    if site_match:
        confirmed_claims.append(
            {
                "category": "Deliverable",
                "text": f"Core product: {site_match.group(2).strip()}",
                "verbatim_quote": site_match.group(0).strip(),
                "reason": "Explicitly stated deliverable.",
            }
        )

    page_match = re.search(
        r"(\d+[\s-]*page[s]?(?:\s*\([^)]+\))?)",
        source_text,
        re.IGNORECASE,
    )
    if page_match:
        confirmed_claims.append(
            {
                "category": "Pages & Scope",
                "text": f"Page scope: {page_match.group(1).strip()}",
                "verbatim_quote": page_match.group(1).strip(),
                "reason": "Explicit page count stated.",
            }
        )

    feature_matches = re.findall(
        r"(contact form|booking form|appointment booking form|razorpay checkout|stripe checkout|product catalog|admin dashboard|analytics dashboard|user login|authentication|login|dashboard|payment gateway|payment|whatsapp integration|seo|blog|cms)",
        source_text,
        re.IGNORECASE,
    )
    seen_features = set()
    for fm in feature_matches:
        low = fm.lower()
        if low not in seen_features:
            seen_features.add(low)
            confirmed_claims.append(
                {
                    "category": "Feature",
                    "text": f"Include {fm.strip()}",
                    "verbatim_quote": fm.strip(),
                    "reason": "Explicit feature requested.",
                }
            )

    date_match = re.search(
        r"((?:by|before|deadline|launch(?:\s+date)?)\s*[:\-]?\s*(?:\d{1,2}\s+[A-Za-z]+\s+\d{4}|[A-Za-z]+\s+\d{1,2}(?:,?\s*\d{4})?|\d{4}-\d{2}-\d{2}))",
        source_text,
        re.IGNORECASE,
    )
    if date_match:
        confirmed_claims.append(
            {
                "category": "Deadline",
                "text": f"Target deadline: {date_match.group(1).strip()}",
                "verbatim_quote": date_match.group(1).strip(),
                "reason": "Concrete launch date specified.",
            }
        )

    content_match = re.search(
        r"((?:our team|we|client|i)\s+will\s+provide[^.\n]+)",
        source_text,
        re.IGNORECASE,
    )
    if content_match:
        confirmed_claims.append(
            {
                "category": "Content Ownership",
                "text": content_match.group(1).strip(),
                "verbatim_quote": content_match.group(1).strip(),
                "reason": "Content owner explicitly assigned.",
            }
        )

    budget_match = re.search(
        r"(₹\s?[\d,]+(?:\s?[–-]\s?₹?\s?[\d,]+)?|INR\s?[\d,]+(?:\s?[–-]\s?[\d,]+)?|\$\s?[\d,]+(?:\s?[–-]\s?\$?\s?[\d,]+)?)",
        source_text,
        re.IGNORECASE,
    )
    if budget_match:
        confirmed_claims.append(
            {
                "category": "Budget (INR)",
                "text": f"Stated budget: {budget_match.group(1).strip()}",
                "verbatim_quote": budget_match.group(1).strip(),
                "reason": "Budget figure stated in request.",
            }
        )

    dod_match = re.search(
        r"((?:completion|handover|delivery)\s+includes[^.\n]+|(?:deploy(?:ment)?|hosted)\s+on\s+[A-Za-z0-9._-]+[^.\n]*)",
        source_text,
        re.IGNORECASE,
    )
    if dod_match:
        confirmed_claims.append(
            {
                "category": "Definition of Done",
                "text": dod_match.group(1).strip(),
                "verbatim_quote": dod_match.group(1).strip(),
                "reason": "Acceptance criteria explicitly stated.",
            }
        )

    # Also capture bullet-point deliverables across multi-paragraph emails
    for line in source_text.splitlines():
        bullet = re.match(r"^\s*(?:[-*•]|\d+[.)])\s+(.{8,120})$", line.strip())
        if bullet:
            item_txt = bullet.group(1).strip()
            if not any(item_txt.lower() in c["verbatim_quote"].lower() for c in confirmed_claims):
                confirmed_claims.append(
                    {
                        "category": "Deliverable",
                        "text": item_txt,
                        "verbatim_quote": item_txt,
                        "reason": "Explicitly listed bullet requirement.",
                    }
                )

    for term, reason in VAGUE_LEXICON:
        m = re.search(rf"\b{re.escape(term)}\b", source_text, re.IGNORECASE)
        if m:
            vague_claims.append(
                {
                    "text": f'Ambiguous term "{m.group(0)}" needs concrete criteria',
                    "verbatim_quote": m.group(0),
                    "reason": reason,
                }
            )

    brief = {
        "overview": site_match.group(0).strip() if site_match else "To be confirmed",
        "pages": page_match.group(1).strip() if page_match else "To be confirmed",
        "features": ", ".join(dict.fromkeys(f.strip() for f in feature_matches))
        if feature_matches
        else "To be confirmed",
        "contentOwner": content_match.group(1).strip() if content_match else "To be confirmed",
        "deadline": date_match.group(1).strip() if date_match else "To be confirmed",
        "budget": budget_match.group(1).strip() if budget_match else "To be confirmed",
        "definitionOfDone": dod_match.group(1).strip() if dod_match else "To be confirmed",
    }

    checklist = [c["text"] for c in confirmed_claims]
    if not checklist:
        checklist = ["Confirm core deliverable with client before starting"]

    questions: List[Dict[str, str]] = []
    if not page_match:
        questions.append(
            {
                "priority": "High",
                "field": "pages",
                "text": "How many pages are needed, and what are their names (e.g., Home, About, Contact)?",
            }
        )
    if not feature_matches:
        questions.append(
            {
                "priority": "High",
                "field": "features",
                "text": "Which interactive features must work at launch (forms, booking, payments, login)?",
            }
        )
    if not content_match:
        questions.append(
            {
                "priority": "High",
                "field": "contentOwner",
                "text": "Will you provide all final text, logos, and images, or should we create them?",
            }
        )
    if not date_match:
        questions.append(
            {
                "priority": "High",
                "field": "deadline",
                "text": "What exact calendar launch date are you targeting?",
            }
        )
    if vague_claims:
        questions.append(
            {
                "priority": "Medium",
                "field": "overview",
                "text": "Can you share 2–3 reference websites whose style matches what you envision?",
            }
        )
    if not dod_match:
        questions.append(
            {
                "priority": "Medium",
                "field": "definitionOfDone",
                "text": "Does completion include domain/hosting setup and a fixed number of revision rounds?",
            }
        )
    if not budget_match:
        questions.append(
            {
                "priority": "Medium",
                "field": "budget",
                "text": "What is your target budget range in INR (₹)?",
            }
        )

    return {
        "brief": brief,
        "confirmed_claims": confirmed_claims,
        "vague_claims": vague_claims,
        "checklist": checklist,
        "questions": questions,
    }


def call_gemini_structured(scrubbed_text: str, api_key: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Call Gemini REST API with strict JSON Schema output. Returns (parsed_json, engine_label)."""
    if not api_key:
        return None, "deterministic-nlp-fallback"

    system_prompt = (
        "You are BriefReady's Zero-Assumption Scope Auditor. Extract ONLY explicitly stated "
        "requirements from the client message. Rules:\n"
        "1. Every confirmed_claim and vague_claim MUST include an exact substring verbatim_quote "
        "copied character-for-character from the input text.\n"
        "2. NEVER invent deadlines, page counts, features, budgets, or content ownership. "
        "If not explicitly stated in the input, set that brief field to 'To be confirmed'.\n"
        "3. Flag subjective adjectives (modern, quickly, asap, simple, clean, fast, basic, nice, soon) "
        "under vague_claims with the exact word as verbatim_quote.\n"
        "4. Generate concise, prioritized clarification questions for missing/vague fields."
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": scrubbed_text}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
            "responseSchema": GEMINI_RESPONSE_SCHEMA,
        },
    }

    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(url, params={"key": api_key}, json=payload)
            resp.raise_for_status()
            data = resp.json()
            text_out = data["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(text_out)
            return parsed, f"gemini:{GEMINI_MODEL}"
    except Exception:
        return None, "deterministic-nlp-fallback"


def apply_quote_verification_gate(
    extracted: Dict[str, Any],
    raw_text: str,
    scrubbed_text: str,
    pii_count: int,
    ephemeral_mode: bool,
    engine: str,
    latency_ms: int,
) -> Dict[str, Any]:
    """Programmatically verify every claim's verbatim quote against source text."""
    source_for_gate = scrubbed_text if ephemeral_mode else raw_text
    items: List[Dict[str, Any]] = []
    id_counter = 1
    downgraded_quotes = 0
    vague_found = 0

    for claim in extracted.get("confirmed_claims", []):
        quote = (claim.get("verbatim_quote") or "").strip()
        offsets = find_quote_offset(source_for_gate, quote) or find_quote_offset(raw_text, quote)
        if offsets is not None:
            matched_quote = source_for_gate[offsets[0] : offsets[1]] if find_quote_offset(source_for_gate, quote) else quote
            items.append(
                {
                    "id": f"item_{id_counter}",
                    "status": "Confirmed",
                    "category": claim.get("category", "Deliverable"),
                    "text": claim.get("text", ""),
                    "quote": matched_quote,
                    "offsets": [offsets[0], offsets[1]],
                    "reason": claim.get("reason", "Explicitly stated in request."),
                    "verified": True,
                }
            )
        else:
            downgraded_quotes += 1
            items.append(
                {
                    "id": f"item_{id_counter}",
                    "status": "Unclear",
                    "category": claim.get("category", "Deliverable"),
                    "text": claim.get("text", ""),
                    "quote": "",
                    "offsets": None,
                    "reason": (claim.get("reason", "") + " (Downgraded by Quote Gate — verbatim quote not found in source)").strip(),
                    "verified": False,
                }
            )
        id_counter += 1

    # Always scan vague lexicon deterministically + merge LLM vague claims
    seen_vague = set()
    for vc in extracted.get("vague_claims", []):
        quote = (vc.get("verbatim_quote") or "").strip()
        offsets = find_quote_offset(source_for_gate, quote)
        if offsets is not None:
            vague_found += 1
            seen_vague.add(quote.lower())
            items.append(
                {
                    "id": f"item_{id_counter}",
                    "status": "Unclear",
                    "category": "Vague Wording",
                    "text": vc.get("text", f'Ambiguous term "{quote}" needs concrete criteria'),
                    "quote": source_for_gate[offsets[0] : offsets[1]],
                    "offsets": [offsets[0], offsets[1]],
                    "reason": vc.get("reason", "Subjective requirement needs measurable criteria."),
                    "verified": True,
                }
            )
            id_counter += 1
        elif quote:
            downgraded_quotes += 1

    for term, reason in VAGUE_LEXICON:
        if term.lower() not in seen_vague:
            m = re.search(rf"\b{re.escape(term)}\b", source_for_gate, re.IGNORECASE)
            if m:
                vague_found += 1
                seen_vague.add(term.lower())
                items.append(
                    {
                        "id": f"item_{id_counter}",
                        "status": "Unclear",
                        "category": "Vague Wording",
                        "text": f'Ambiguous term "{m.group(0)}" needs concrete criteria',
                        "quote": m.group(0),
                        "offsets": [m.start(), m.end()],
                        "reason": reason,
                        "verified": True,
                    }
                )
                id_counter += 1

    # Verify brief fields: if a field is not "To be confirmed", ensure evidence exists in source
    raw_brief = dict(extracted.get("brief", {}))
    verified_quotes_lower = " ".join(it["quote"].lower() for it in items if it.get("quote"))
    brief: Dict[str, str] = {}
    for key in ["overview", "pages", "features", "contentOwner", "deadline", "budget", "definitionOfDone"]:
        val = str(raw_brief.get(key) or "To be confirmed").strip()
        if not val or val.lower() in {"none", "n/a", "null", "unknown", "to be confirmed"}:
            brief[key] = "To be confirmed"
            continue
        # Check if value or its key words appear in source_for_gate
        tokens = [t for t in re.split(r"[\s,()/]+", val) if len(t) >= 3]
        if find_quote_offset(source_for_gate, val) or any(t.lower() in source_for_gate.lower() or t.lower() in verified_quotes_lower for t in tokens):
            brief[key] = val
        else:
            downgraded_quotes += 1
            brief[key] = "To be confirmed"

    # Mandatory missing-scope checks
    missing_specs = [
        ("pages", "Pages & Scope", "Number of pages and site map not stated.", "Directly sets build effort & price."),
        ("features", "Features", "Interactive features (forms, auth, payments) unstated.", "Prevents mid-sprint scope creep."),
        ("contentOwner", "Content Ownership", "Owner of final text, logo, and images unstated.", "Common cause of launch delays."),
        ("deadline", "Deadline", "No concrete target launch date provided.", "Required for sprint planning."),
        ("definitionOfDone", "Definition of Done", "Hosting, domain setup, and revision rounds unstated.", "Prevents unpaid extra revisions."),
        ("budget", "Budget (INR)", "Target budget range in ₹ INR not specified.", "Aligns technical scope with budget."),
    ]
    for field_key, category, msg, why in missing_specs:
        if brief.get(field_key, "To be confirmed").lower() == "to be confirmed":
            items.append(
                {
                    "id": f"item_{id_counter}",
                    "status": "Missing",
                    "category": category,
                    "text": msg,
                    "quote": "",
                    "offsets": None,
                    "reason": why,
                    "verified": True,
                }
            )
            id_counter += 1

    confirmed_items = [it for it in items if it["status"] == "Confirmed"]
    unclear_items = [it for it in items if it["status"] == "Unclear"]
    missing_items = [it for it in items if it["status"] == "Missing"]

    checklist_raw = extracted.get("checklist") or [it["text"] for it in confirmed_items]
    checklist = [
        {"id": f"chk_{idx + 1}", "text": str(txt), "done": False}
        for idx, txt in enumerate(checklist_raw)
        if str(txt).strip()
    ]
    if not checklist:
        checklist = [{"id": "chk_1", "text": "Confirm core deliverable with client before starting", "done": False}]

    questions_raw = extracted.get("questions") or []
    questions = []
    seen_fields = set()
    for idx, q in enumerate(questions_raw):
        f = q.get("field", "overview")
        seen_fields.add(f)
        questions.append(
            {
                "id": f"q_{idx + 1}",
                "priority": q.get("priority", "High"),
                "field": f,
                "text": q.get("text", ""),
                "include": True,
                "answer": "",
            }
        )

    # Ensure every Missing brief field has a question
    fallback_q_map = {
        "pages": ("High", "How many pages are needed, and what are their names (e.g., Home, About, Contact)?"),
        "features": ("High", "Which interactive features must work at launch (forms, booking, payments, login)?"),
        "contentOwner": ("High", "Will you provide all final text, logos, and images, or should we create them?"),
        "deadline": ("High", "What exact calendar launch date are you targeting?"),
        "definitionOfDone": ("Medium", "Does completion include domain/hosting setup and a fixed number of revision rounds?"),
        "budget": ("Medium", "What is your target budget range in INR (₹)?"),
    }
    for f_key, (prio, q_txt) in fallback_q_map.items():
        if brief[f_key] == "To be confirmed" and f_key not in seen_fields:
            questions.append(
                {
                    "id": f"q_{len(questions) + 1}",
                    "priority": prio,
                    "field": f_key,
                    "text": q_txt,
                    "include": True,
                    "answer": "",
                }
            )

    return {
        "rawText": raw_text.strip(),
        "scrubbedText": scrubbed_text,
        "items": items,
        "brief": brief,
        "checklist": checklist,
        "questions": questions,
        "meta": {
            "vagueFound": vague_found,
            "piiCount": pii_count,
            "ephemeralMode": ephemeral_mode,
            "confirmedCount": len(confirmed_items),
            "unclearCount": len(unclear_items),
            "missingCount": len(missing_items),
            "downgradedQuotes": downgraded_quotes,
            "extractionEngine": engine,
            "latencyMs": latency_ms,
        },
    }


def run_full_analysis(
    raw_text: str,
    ephemeral_mode: bool = True,
    override_api_key: Optional[str] = None,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    scrubbed_text, pii_count = scrub_pii(raw_text, ephemeral_mode)
    api_key = (override_api_key or GEMINI_API_KEY).strip()
    extracted, engine = call_gemini_structured(scrubbed_text, api_key)
    if extracted is None:
        extracted = deterministic_multi_paragraph_extract(scrubbed_text)
        engine = "deterministic-nlp-fallback"
    latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
    return apply_quote_verification_gate(
        extracted=extracted,
        raw_text=raw_text,
        scrubbed_text=scrubbed_text,
        pii_count=pii_count,
        ephemeral_mode=ephemeral_mode,
        engine=engine,
        latency_ms=latency_ms,
    )


# ---------------------------------------------------------------------------
# PostgreSQL (Supabase / Neon) + Local SQLite Fallback Storage
# ---------------------------------------------------------------------------
class DatabaseStore:
    def __init__(self) -> None:
        self.mode = "sqlite"
        self.pg_driver = None
        if DATABASE_URL:
            try:
                import psycopg  # type: ignore
                self.pg_driver = ("psycopg", psycopg)
                self.mode = "postgres"
            except ImportError:
                try:
                    import psycopg2  # type: ignore
                    self.pg_driver = ("psycopg2", psycopg2)
                    self.mode = "postgres"
                except ImportError:
                    self.mode = "sqlite"
        self.init_db()

    def _pg_conn(self):
        name, mod = self.pg_driver
        return mod.connect(DATABASE_URL)

    def _sqlite_conn(self):
        conn = sqlite3.connect(str(LOCAL_SQLITE_PATH))
        conn.row_factory = sqlite3.Row
        return conn

    def init_db(self) -> None:
        if self.mode == "postgres":
            try:
                schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
                with self._pg_conn() as conn:
                    with conn.cursor() as cur:
                        cur.execute(schema_sql)
                    conn.commit()
            except Exception:
                # Fall back to SQLite if remote Postgres isn't reachable yet
                self.mode = "sqlite"

        if self.mode == "sqlite":
            with self._sqlite_conn() as conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS briefs (
                        id TEXT PRIMARY KEY,
                        share_slug TEXT UNIQUE NOT NULL,
                        title TEXT NOT NULL,
                        project_type TEXT DEFAULT 'Website',
                        status TEXT NOT NULL DEFAULT 'Draft Audit',
                        client_email TEXT DEFAULT 'client@startup.in',
                        owner_email TEXT DEFAULT 'sanjay@briefready.dev',
                        raw_text TEXT NOT NULL,
                        scrubbed_text TEXT NOT NULL DEFAULT '',
                        analysis_json TEXT NOT NULL,
                        original_snapshot_json TEXT NOT NULL,
                        edited_brief_md TEXT NOT NULL DEFAULT '',
                        checklist_json TEXT NOT NULL DEFAULT '[]',
                        questions_json TEXT NOT NULL DEFAULT '[]',
                        client_signoff_name TEXT DEFAULT '',
                        approved_at TEXT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS telemetry_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        brief_id TEXT NULL,
                        latency_ms INTEGER NOT NULL,
                        confirmed_count INTEGER NOT NULL,
                        unclear_count INTEGER NOT NULL,
                        missing_count INTEGER NOT NULL,
                        downgraded_quotes INTEGER DEFAULT 0,
                        pii_redacted INTEGER DEFAULT 0,
                        extraction_engine TEXT DEFAULT 'deterministic-nlp-fallback',
                        ephemeral_mode INTEGER DEFAULT 1,
                        created_at TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS user_sessions (
                        session_token TEXT PRIMARY KEY,
                        email TEXT NOT NULL,
                        role TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.commit()
        self.seed_defaults_if_empty()

    def seed_defaults_if_empty(self) -> None:
        existing = self.list_briefs()
        if existing:
            return
        samples = [
            {
                "id": str(uuid.uuid4()),
                "share_slug": "br-studio01",
                "title": "Modern Studio Website",
                "project_type": "Website",
                "status": "Questions Sent",
                "client_email": "client@startup.in",
                "raw_text": "Build a modern website quickly for our studio. Contact me at founder@acme.in or +91 9876543210.",
            },
            {
                "id": str(uuid.uuid4()),
                "share_slug": "br-store02",
                "title": "Simple Online Store",
                "project_type": "E-Commerce Store",
                "status": "Awaiting Audit",
                "client_email": "client@startup.in",
                "raw_text": "Need a simple online store ASAP with a clean product catalog and Razorpay checkout. Budget around ₹45,000.",
            },
        ]
        for s in samples:
            analysis = run_full_analysis(s["raw_text"], ephemeral_mode=True)
            self.create_brief(
                title=s["title"],
                project_type=s["project_type"],
                status=s["status"],
                client_email=s["client_email"],
                analysis=analysis,
                brief_id=s["id"],
                share_slug=s["share_slug"],
            )

    def _row_to_brief_dict(self, row: Any, is_pg: bool = False) -> Dict[str, Any]:
        if is_pg:
            (
                bid,
                share_slug,
                title,
                project_type,
                status,
                client_email,
                owner_email,
                raw_text,
                scrubbed_text,
                analysis_json,
                orig_snap,
                edited_md,
                checklist_json,
                questions_json,
                signoff_name,
                approved_at,
                created_at,
                updated_at,
            ) = row
            analysis = analysis_json if isinstance(analysis_json, dict) else json.loads(analysis_json)
            snapshot = orig_snap if isinstance(orig_snap, dict) else json.loads(orig_snap or "{}")
            return {
                "id": str(bid),
                "shareSlug": share_slug,
                "title": title,
                "type": project_type,
                "status": status,
                "clientEmail": client_email,
                "ownerEmail": owner_email,
                "createdAt": created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at),
                "updatedAt": updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at),
                "approvedAt": approved_at.isoformat() if approved_at and hasattr(approved_at, "isoformat") else approved_at,
                "clientSignoffName": signoff_name or "",
                "analysis": analysis,
                "originalSnapshot": snapshot,
            }
        return {
            "id": row["id"],
            "shareSlug": row["share_slug"],
            "title": row["title"],
            "type": row["project_type"],
            "status": row["status"],
            "clientEmail": row["client_email"],
            "ownerEmail": row["owner_email"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "approvedAt": row["approved_at"],
            "clientSignoffName": row["client_signoff_name"] or "",
            "analysis": json.loads(row["analysis_json"]),
            "originalSnapshot": json.loads(row["original_snapshot_json"] or "{}"),
        }

    def list_briefs(self) -> List[Dict[str, Any]]:
        if self.mode == "postgres":
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id, share_slug, title, project_type, status, client_email, owner_email,
                               raw_text, scrubbed_text, analysis_json, original_snapshot_json,
                               edited_brief_md, checklist_json, questions_json, client_signoff_name,
                               approved_at, created_at, updated_at
                        FROM briefs ORDER BY updated_at DESC
                        """
                    )
                    return [self._row_to_brief_dict(r, is_pg=True) for r in cur.fetchall()]
        with self._sqlite_conn() as conn:
            rows = conn.execute("SELECT * FROM briefs ORDER BY updated_at DESC").fetchall()
            return [self._row_to_brief_dict(r, is_pg=False) for r in rows]

    def get_brief_by_slug(self, share_slug: str) -> Optional[Dict[str, Any]]:
        if self.mode == "postgres":
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id, share_slug, title, project_type, status, client_email, owner_email,
                               raw_text, scrubbed_text, analysis_json, original_snapshot_json,
                               edited_brief_md, checklist_json, questions_json, client_signoff_name,
                               approved_at, created_at, updated_at
                        FROM briefs WHERE share_slug = %s
                        """,
                        (share_slug,),
                    )
                    row = cur.fetchone()
                    return self._row_to_brief_dict(row, is_pg=True) if row else None
        with self._sqlite_conn() as conn:
            row = conn.execute("SELECT * FROM briefs WHERE share_slug = ?", (share_slug,)).fetchone()
            return self._row_to_brief_dict(row, is_pg=False) if row else None

    def create_brief(
        self,
        title: str,
        project_type: str,
        status: str,
        client_email: str,
        analysis: Dict[str, Any],
        brief_id: Optional[str] = None,
        share_slug: Optional[str] = None,
        owner_email: str = "sanjay@briefready.dev",
    ) -> Dict[str, Any]:
        bid = brief_id or str(uuid.uuid4())
        slug = share_slug or make_share_slug()
        ts = now_iso()
        snapshot = {
            "rawText": analysis.get("rawText", ""),
            "scrubbedText": analysis.get("scrubbedText", ""),
            "brief": dict(analysis.get("brief", {})),
            "vagueTerms": [it.get("quote") for it in analysis.get("items", []) if it.get("status") == "Unclear" and it.get("quote")],
            "missingFields": [it.get("category") for it in analysis.get("items", []) if it.get("status") == "Missing"],
            "capturedAt": ts,
        }
        analysis_str = json.dumps(analysis)
        snap_str = json.dumps(snapshot)
        chk_str = json.dumps(analysis.get("checklist", []))
        q_str = json.dumps(analysis.get("questions", []))

        if self.mode == "postgres":
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO briefs (
                            id, share_slug, title, project_type, status, client_email, owner_email,
                            raw_text, scrubbed_text, analysis_json, original_snapshot_json,
                            edited_brief_md, checklist_json, questions_json
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s::jsonb, %s::jsonb)
                        """,
                        (
                            bid,
                            slug,
                            title,
                            project_type,
                            status,
                            client_email,
                            owner_email,
                            analysis.get("rawText", ""),
                            analysis.get("scrubbedText", ""),
                            analysis_str,
                            snap_str,
                            "",
                            chk_str,
                            q_str,
                        ),
                    )
                conn.commit()
        else:
            with self._sqlite_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO briefs (
                        id, share_slug, title, project_type, status, client_email, owner_email,
                        raw_text, scrubbed_text, analysis_json, original_snapshot_json,
                        edited_brief_md, checklist_json, questions_json, client_signoff_name,
                        approved_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bid,
                        slug,
                        title,
                        project_type,
                        status,
                        client_email,
                        owner_email,
                        analysis.get("rawText", ""),
                        analysis.get("scrubbedText", ""),
                        analysis_str,
                        snap_str,
                        "",
                        chk_str,
                        q_str,
                        "",
                        None,
                        ts,
                        ts,
                    ),
                )
                conn.commit()

        return self.get_brief_by_slug(slug)  # type: ignore

    def update_brief(
        self,
        brief_id: str,
        status: Optional[str] = None,
        analysis: Optional[Dict[str, Any]] = None,
        title: Optional[str] = None,
        client_signoff_name: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        ts = now_iso()
        approved_at = ts if status == "Client Approved" else None

        if self.mode == "postgres":
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT share_slug, title, status, analysis_json, client_signoff_name, approved_at FROM briefs WHERE id = %s", (brief_id,))
                    row = cur.fetchone()
                    if not row:
                        return None
                    slug, old_title, old_status, old_a, old_sign, old_app = row
                    new_title = title or old_title
                    new_status = status or old_status
                    new_analysis = analysis if analysis is not None else (old_a if isinstance(old_a, dict) else json.loads(old_a))
                    new_sign = client_signoff_name if client_signoff_name is not None else (old_sign or "")
                    new_app = approved_at or old_app
                    cur.execute(
                        """
                        UPDATE briefs
                        SET title = %s, status = %s, analysis_json = %s::jsonb,
                            checklist_json = %s::jsonb, questions_json = %s::jsonb,
                            client_signoff_name = %s, approved_at = %s, updated_at = NOW()
                        WHERE id = %s
                        """,
                        (
                            new_title,
                            new_status,
                            json.dumps(new_analysis),
                            json.dumps(new_analysis.get("checklist", [])),
                            json.dumps(new_analysis.get("questions", [])),
                            new_sign,
                            new_app,
                            brief_id,
                        ),
                    )
                conn.commit()
            return self.get_brief_by_slug(slug)

        with self._sqlite_conn() as conn:
            row = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
            if not row:
                return None
            new_title = title or row["title"]
            new_status = status or row["status"]
            new_analysis = analysis if analysis is not None else json.loads(row["analysis_json"])
            new_sign = client_signoff_name if client_signoff_name is not None else (row["client_signoff_name"] or "")
            new_app = approved_at or row["approved_at"]
            conn.execute(
                """
                UPDATE briefs
                SET title = ?, status = ?, analysis_json = ?, checklist_json = ?, questions_json = ?,
                    client_signoff_name = ?, approved_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_status,
                    json.dumps(new_analysis),
                    json.dumps(new_analysis.get("checklist", [])),
                    json.dumps(new_analysis.get("questions", [])),
                    new_sign,
                    new_app,
                    ts,
                    brief_id,
                ),
            )
            conn.commit()
            return self.get_brief_by_slug(row["share_slug"])

    def record_telemetry(self, brief_id: Optional[str], analysis: Dict[str, Any]) -> None:
        meta = analysis.get("meta", {})
        if self.mode == "postgres":
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO telemetry_events (
                            brief_id, latency_ms, confirmed_count, unclear_count, missing_count,
                            downgraded_quotes, pii_redacted, extraction_engine, ephemeral_mode
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            brief_id,
                            int(meta.get("latencyMs", 1)),
                            int(meta.get("confirmedCount", 0)),
                            int(meta.get("unclearCount", 0)),
                            int(meta.get("missingCount", 0)),
                            int(meta.get("downgradedQuotes", 0)),
                            int(meta.get("piiCount", 0)),
                            str(meta.get("extractionEngine", "deterministic-nlp-fallback")),
                            bool(meta.get("ephemeralMode", True)),
                        ),
                    )
                conn.commit()
        else:
            with self._sqlite_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO telemetry_events (
                        brief_id, latency_ms, confirmed_count, unclear_count, missing_count,
                        downgraded_quotes, pii_redacted, extraction_engine, ephemeral_mode, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        brief_id,
                        int(meta.get("latencyMs", 1)),
                        int(meta.get("confirmedCount", 0)),
                        int(meta.get("unclearCount", 0)),
                        int(meta.get("missingCount", 0)),
                        int(meta.get("downgradedQuotes", 0)),
                        int(meta.get("piiCount", 0)),
                        str(meta.get("extractionEngine", "deterministic-nlp-fallback")),
                        1 if meta.get("ephemeralMode", True) else 0,
                        now_iso(),
                    ),
                )
                conn.commit()

    def get_telemetry_summary(self) -> Dict[str, Any]:
        if self.mode == "postgres":
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT COUNT(*), COALESCE(AVG(latency_ms), 0),
                               COALESCE(SUM(downgraded_quotes), 0), COALESCE(SUM(pii_redacted), 0)
                        FROM telemetry_events
                        """
                    )
                    total, avg_lat, downgraded, pii = cur.fetchone()
                    return {
                        "dbBackend": "PostgreSQL (Supabase/Neon)",
                        "totalRuns": int(total),
                        "avgLatencyMs": round(float(avg_lat), 1),
                        "downgradedQuotes": int(downgraded),
                        "piiRedacted": int(pii),
                    }
        with self._sqlite_conn() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) as total, COALESCE(AVG(latency_ms), 0) as avg_lat,
                       COALESCE(SUM(downgraded_quotes), 0) as downgraded,
                       COALESCE(SUM(pii_redacted), 0) as pii
                FROM telemetry_events
                """
            ).fetchone()
            return {
                "dbBackend": "Local SQLite (PostgreSQL Schema Compatible)",
                "totalRuns": int(row["total"]),
                "avgLatencyMs": round(float(row["avg_lat"]), 1),
                "downgradedQuotes": int(row["downgraded"]),
                "piiRedacted": int(row["pii"]),
            }

    def create_session(self, email: str, role: str, display_name: str) -> Dict[str, str]:
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
        created = now_iso()
        if self.mode == "postgres":
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO user_sessions (session_token, email, role, display_name, expires_at)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (token, email, role, display_name, expires),
                    )
                conn.commit()
        else:
            with self._sqlite_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO user_sessions (session_token, email, role, display_name, expires_at, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (token, email, role, display_name, expires, created),
                )
                conn.commit()
        return {"token": token, "email": email, "role": role, "name": display_name, "expiresAt": expires}

    def get_session(self, token: str) -> Optional[Dict[str, str]]:
        if not token:
            return None
        if self.mode == "postgres":
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT email, role, display_name, expires_at FROM user_sessions WHERE session_token = %s",
                        (token,),
                    )
                    row = cur.fetchone()
                    if not row:
                        return None
                    email, role, name, exp = row
                    return {"token": token, "email": email, "role": role, "name": name, "expiresAt": str(exp)}
        with self._sqlite_conn() as conn:
            row = conn.execute(
                "SELECT email, role, display_name, expires_at FROM user_sessions WHERE session_token = ?",
                (token,),
            ).fetchone()
            if not row:
                return None
            return {
                "token": token,
                "email": row["email"],
                "role": row["role"],
                "name": row["display_name"],
                "expiresAt": row["expires_at"],
            }

    def delete_session(self, token: str) -> None:
        if not token:
            return
        if self.mode == "postgres":
            with self._pg_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM user_sessions WHERE session_token = %s", (token,))
                conn.commit()
        else:
            with self._sqlite_conn() as conn:
                conn.execute("DELETE FROM user_sessions WHERE session_token = ?", (token,))
                conn.commit()


store = DatabaseStore()


# ---------------------------------------------------------------------------
# FastAPI App & Pydantic Schemas
# ---------------------------------------------------------------------------
app = FastAPI(title="BriefReady API", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS if ALLOWED_ORIGINS != ["*"] else ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class LoginRequest(BaseModel):
    email: str
    password: str


class AnalyzeRequest(BaseModel):
    raw_text: str = Field(..., min_length=3, max_length=10000)
    ephemeral_mode: bool = True
    title: Optional[str] = "Untitled Client Request"
    project_type: Optional[str] = "Website"
    client_email: Optional[str] = "client@startup.in"
    save_to_db: bool = True
    gemini_api_key: Optional[str] = None


class BriefCreateRequest(BaseModel):
    title: str
    type: str = "Website"
    status: str = "Awaiting Audit"
    clientEmail: str = "client@startup.in"
    analysis: Dict[str, Any]


class BriefUpdateRequest(BaseModel):
    title: Optional[str] = None
    status: Optional[str] = None
    analysis: Optional[Dict[str, Any]] = None
    clientSignoffName: Optional[str] = None


@app.get("/api/v1/health")
def health():
    return {
        "status": "ok",
        "service": "briefready-api",
        "version": "3.0.0",
        "db_mode": store.mode,
        "gemini_configured": bool(GEMINI_API_KEY),
        "round3_features": [
            "gemini_structured_extraction_with_quote_gate",
            "postgresql_persistence_and_shareable_links",
            "client_ready_pdf_and_original_vs_approved_diff",
        ],
    }


@app.post("/api/v1/auth/login")
def login(req: LoginRequest):
    email = req.email.strip().lower()
    acct = ACCOUNTS.get(email)
    if not acct or acct["pass"] != req.password:
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    session = store.create_session(email, acct["role"], acct["name"])
    return session


@app.get("/api/v1/auth/me")
def auth_me(authorization: Optional[str] = Header(default=None)):
    token = (authorization or "").replace("Bearer ", "").strip()
    sess = store.get_session(token)
    if not sess:
        raise HTTPException(status_code=401, detail="Session expired or invalid.")
    return sess


@app.post("/api/v1/auth/logout")
def auth_logout(authorization: Optional[str] = Header(default=None)):
    token = (authorization or "").replace("Bearer ", "").strip()
    store.delete_session(token)
    return {"ok": True}


@app.post("/api/v1/analyze")
def analyze(req: AnalyzeRequest, x_gemini_key: Optional[str] = Header(default=None)):
    analysis = run_full_analysis(
        raw_text=req.raw_text,
        ephemeral_mode=req.ephemeral_mode,
        override_api_key=req.gemini_api_key or x_gemini_key,
    )
    saved_brief = None
    if req.save_to_db:
        saved_brief = store.create_brief(
            title=req.title or "Untitled Client Request",
            project_type=req.project_type or "Website",
            status="Draft Audit",
            client_email=req.client_email or "client@startup.in",
            analysis=analysis,
        )
        store.record_telemetry(saved_brief["id"], analysis)
    else:
        store.record_telemetry(None, analysis)

    return {
        "analysis": analysis,
        "brief": saved_brief,
    }


@app.get("/api/v1/briefs")
def list_briefs():
    return {"projects": store.list_briefs(), "telemetry": store.get_telemetry_summary()}


@app.post("/api/v1/briefs")
def create_brief(req: BriefCreateRequest):
    brief = store.create_brief(
        title=req.title,
        project_type=req.type,
        status=req.status,
        client_email=req.clientEmail,
        analysis=req.analysis,
    )
    return {"project": brief}


@app.put("/api/v1/briefs/{brief_id}")
def update_brief(brief_id: str, req: BriefUpdateRequest):
    updated = store.update_brief(
        brief_id=brief_id,
        status=req.status,
        analysis=req.analysis,
        title=req.title,
        client_signoff_name=req.clientSignoffName,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Brief not found.")
    return {"project": updated}


@app.get("/api/v1/briefs/{brief_id}/diff")
def get_brief_diff(brief_id: str):
    """Compute Original-vs-Approved Scope Diff metrics and item evolution."""
    briefs = store.list_briefs()
    proj = next((b for b in briefs if b.get("id") == brief_id or b.get("shareSlug") == brief_id), None)
    if not proj:
        raise HTTPException(status_code=404, detail="Brief not found.")
    orig = proj.get("originalSnapshot") or {}
    curr = proj.get("analysis") or {}
    orig_items = orig.get("items") or []
    curr_items = curr.get("items") or []

    def count_by_status(items_list):
        c = sum(1 for it in items_list if it.get("status") == "Confirmed")
        u = sum(1 for it in items_list if it.get("status") == "Unclear")
        m = sum(1 for it in items_list if it.get("status") == "Missing")
        total = max(1, c + u + m)
        return {"confirmed": c, "unclear": u, "missing": m, "clarityScore": round((c / total) * 100)}

    orig_stats = count_by_status(orig_items) if orig_items else count_by_status(curr_items)
    curr_stats = count_by_status(curr_items)
    return {
        "briefId": proj.get("id"),
        "shareSlug": proj.get("shareSlug"),
        "title": proj.get("title"),
        "status": proj.get("status"),
        "approvedAt": proj.get("approvedAt"),
        "clientSignoffName": proj.get("clientSignoffName", ""),
        "original": orig_stats,
        "current": curr_stats,
        "delta": {
            "confirmedGain": curr_stats["confirmed"] - orig_stats["confirmed"],
            "unclearResolved": orig_stats["unclear"] - curr_stats["unclear"],
            "missingResolved": orig_stats["missing"] - curr_stats["missing"],
            "clarityGainPct": curr_stats["clarityScore"] - orig_stats["clarityScore"],
        },
    }


@app.get("/api/v1/b/{share_slug}")
def get_public_brief(share_slug: str):
    brief = store.get_brief_by_slug(share_slug)
    if not brief:
        raise HTTPException(status_code=404, detail="Shared brief not found.")
    return {"project": brief}


@app.get("/api/v1/telemetry")
def get_telemetry():
    return store.get_telemetry_summary()


# Serve assets and SPA routes (/ and /b/{share_slug}) when run via uvicorn
if (BASE_DIR / "assets").exists():
    app.mount("/assets", StaticFiles(directory=str(BASE_DIR / "assets")), name="assets")


@app.get("/")
def serve_index():
    return FileResponse(str(BASE_DIR / "index.html"))


@app.get("/b/{share_slug}")
def serve_shared_brief_spa(share_slug: str):
    return FileResponse(str(BASE_DIR / "index.html"))
