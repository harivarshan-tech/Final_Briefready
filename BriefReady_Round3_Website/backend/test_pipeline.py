"""
BriefReady Round 3 — Automated Verification Suite
Tests:
  1. Improvement 1: Ephemeral PII Scrubber, Vague-Term Scanner, Verbatim Quote Verification Gate, POST /api/v1/analyze
  2. Improvement 2: Persistent Sessions (/api/v1/auth/login, /me), DB Persistence (/api/v1/briefs), Shareable /b/{share_slug}
  3. Improvement 3: Original-vs-Approved Scope Diff (/api/v1/briefs/{brief_id}/diff) & Telemetry (/api/v1/telemetry)
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
from backend import main as bm


def run_all_tests():
    client = TestClient(bm.app)

    # 1. Health check (v3.0.0)
    r = client.get("/api/v1/health")
    assert r.status_code == 200, f"Health failed: {r.status_code}"
    health = r.json()
    assert health["status"] == "ok"
    assert health["version"] == "3.0.0"
    assert len(health.get("round3_features", [])) == 3
    print("[PASS] 1. GET /api/v1/health -> v3.0.0")

    # 2. Ephemeral PII Scrubber
    raw_pii = "Reach me at founder@acme.in or +91 9876543210 for a modern website ASAP."
    scrubbed, pii_count = bm.scrub_pii(raw_pii)
    assert "founder@acme.in" not in scrubbed
    assert "9876543210" not in scrubbed
    assert "[PROTECTED_EMAIL_" in scrubbed
    assert "[PROTECTED_PHONE_" in scrubbed
    assert pii_count >= 2
    print(f"[PASS] 2. Ephemeral PII Scrubber -> {pii_count} contacts redacted")

    # 3. Verbatim Quote Verification Gate (downgrades hallucinated quotes)
    source = "Build a 4-page website by 20 December 2026 with Razorpay checkout."
    gated = bm.apply_quote_verification_gate(
        {
            "confirmed_claims": [
                {
                    "category": "Pages",
                    "text": "4-page website",
                    "verbatim_quote": "4-page website",
                    "reason": "Explicitly stated",
                },
                {
                    "category": "Hallucinated Feature",
                    "text": "Quantum AI Blockchain",
                    "verbatim_quote": "we want quantum AI blockchain",
                    "reason": "Fabricated by LLM",
                },
            ],
            "vague_claims": [],
            "missing_items": [],
        },
        source,
        source,
        0,
        True,
        "gemini-2.5-flash",
        35,
    )
    confirmed = [i for i in gated["items"] if i["status"] == "Confirmed"]
    downgraded = [i for i in gated["items"] if not i["verified"]]
    assert len(confirmed) == 1 and confirmed[0]["quote"] == "4-page website"
    assert len(downgraded) == 1 and downgraded[0]["status"] == "Unclear"
    assert gated["meta"]["downgradedQuotes"] == 1
    print("[PASS] 3. Verbatim Quote Verification Gate -> verified kept, hallucination downgraded")

    # 4. POST /api/v1/analyze (with DB save)
    r_an = client.post(
        "/api/v1/analyze",
        json={
            "title": "Test Studio Website",
            "raw_text": "Build a modern website quickly for our studio. Budget is ₹45,000. Contact founder@acme.in or +91 9876543210.",
            "ephemeral_mode": True,
            "save_to_db": True,
        },
    )
    assert r_an.status_code == 200
    payload = r_an.json()
    assert payload["brief"] is not None
    slug = payload["brief"]["shareSlug"]
    brief_id = payload["brief"]["id"]
    assert slug.startswith("br-")
    assert payload["analysis"]["meta"]["piiCount"] >= 2
    print(f"[PASS] 4. POST /api/v1/analyze -> saved brief {brief_id} (slug: /b/{slug})")

    # 5. Auth session persistence
    r_login = client.post(
        "/api/v1/auth/login",
        json={"email": "sanjay@briefready.dev", "password": "builder123"},
    )
    assert r_login.status_code == 200
    token = r_login.json()["token"]
    r_me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r_me.status_code == 200 and r_me.json()["email"] == "sanjay@briefready.dev"
    print("[PASS] 5. Persistent Auth Session -> /api/v1/auth/login + /api/v1/auth/me")

    # 6. Public Read-Only Shareable Brief Link (/api/v1/b/{slug} & /b/{slug})
    r_pub = client.get(f"/api/v1/b/{slug}")
    assert r_pub.status_code == 200
    assert r_pub.json()["project"]["shareSlug"] == slug
    r_spa = client.get(f"/b/{slug}")
    assert r_spa.status_code == 200 and "BriefReady" in r_spa.text
    print(f"[PASS] 6. Shareable Read-Only Brief Link -> /api/v1/b/{slug} & /b/{slug}")

    # 7. Original-vs-Approved Scope Diff Endpoint
    r_diff = client.get(f"/api/v1/briefs/{brief_id}/diff")
    assert r_diff.status_code == 200
    diff_data = r_diff.json()
    assert "original" in diff_data and "current" in diff_data and "delta" in diff_data
    print(f"[PASS] 7. Original-vs-Approved Scope Diff -> clarity={diff_data['current']['clarityScore']}%")

    # 8. Telemetry Summary
    r_tel = client.get("/api/v1/telemetry")
    assert r_tel.status_code == 200
    assert r_tel.json()["totalRuns"] >= 1
    print(f"[PASS] 8. GET /api/v1/telemetry -> totalRuns={r_tel.json()['totalRuns']}")

    print("\nALL 8 ROUND 3 VERIFICATION TESTS PASSED!")


if __name__ == "__main__":
    run_all_tests()
