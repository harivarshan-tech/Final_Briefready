# BriefReady — Dual-Portal Zero-Assumption Project Brief Platform (v3)

Built by **Sanjay** (Frontend), **Harivarshan** (Backend & AI Verification), and **Tejaswini** (Database & Hosting).

## What's Included (All 3 Improvements + Updated 3D Glass Icons)

1. **Improvement 1 — Live FastAPI + Gemini Structured Extraction & Verbatim Quote Gate**
   - `POST /api/v1/analyze` runs deterministic regex PII scrubbing (`[PROTECTED_EMAIL_N]`, `[PROTECTED_PHONE_N]`), calls Gemini (`gemini-2.5-flash`) with strict JSON Schema output (`responseSchema`), and enforces the programmatic **Verbatim Quote Verification Gate** so unverified claims are automatically downgraded and never invented.
   - Works out-of-the-box with automatic multi-paragraph NLP fallback if `GEMINI_API_KEY` is not yet configured.

2. **Improvement 2 — PostgreSQL (Supabase/Neon) Persistence, Persistent Sessions & Shareable `/b/{share_slug}` Links**
   - `infra/schema.sql` defines `briefs`, `telemetry_events`, and `user_sessions` (compatible with Supabase, Neon, or local SQLite fallback when `DATABASE_URL` is unset).
   - Persistent user sessions (`POST /api/v1/auth/login`, `GET /api/v1/auth/me`) survive page reloads, and `GET /b/{share_slug}` (or `#/b/{share_slug}`) opens a dedicated read-only client brief view.

3. **Improvement 3 — One-Click Client-Ready PDF Export & Original-vs-Approved Scope Diff**
   - Generates a formatted, contract-ready PDF (`jsPDF` + print fallback) covering confirmed scope, deliverables checklist, resolved clarifications, and a client sign-off block.
   - Side-by-side **Scope Diff** visually compares the original vague request against the final approved brief with clarity evolution metrics.

## Quick Start

### Option A: Full-Stack Live Mode (Recommended — FastAPI + DB + `/b/{share_slug}`)
```bash
cd BriefReady_Website
pip install -r backend/requirements.txt
# Optional: copy backend/.env.example to backend/.env and set DATABASE_URL & GEMINI_API_KEY
uvicorn backend.main:app --reload --port 8000
```
Then open `http://localhost:8000` in your browser!

### Option B: Static Preview
Open `index.html` directly in any browser (uses local Quote Gate + BroadcastChannel sync fallback automatically).

## Accounts
- **Job Doer (Builder Studio):** `sanjay@briefready.dev` / `builder123`
- **Job Giver (Client Executive Portal):** `client@startup.in` / `client123`

## Protected Contact
- Phone: +91 9087444192
- Email: contact@briefready.in
- All contact details and raw client messages are protected under Ephemeral PII Masking.
