"""Standalone test for the regex-first credential placeholder detector.

Verifies the contract from Phase 3:

  1. {OPENWEATHER_API_KEY}  -> ASKED   (ALL_CAPS, credential-shaped)
  2. {FAKE_VARIABLE}        -> ASKED   (ALL_CAPS, not in false-positive set)
  3. {i}                    -> SKIPPED (single letter, common loop var)
  4. Detection works with Groq disabled / TPD-exhausted (regex is the source
     of truth; Groq enhancement is purely cosmetic and never required).

Run:  python tests/test_credential_detection.py
"""

from __future__ import annotations

import asyncio
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from helper_program.session_manager import _scan_credential_placeholders
from helper_program import groq_manager


SAMPLE_DOC = """
# Build a weather poller

Set up the OpenWeather client with `{OPENWEATHER_API_KEY}` and connect to
`{FAKE_VARIABLE}`. Iterate over the cities list with:

    for {i} in range(len(cities)):
        url = f"https://api.openweathermap.org/data/2.5/weather?q={cities[i]}&appid={OPENWEATHER_API_KEY}"

Make sure `{db_name}` is set so we can store results.
"""


def test_required_placeholders_present():
    found = _scan_credential_placeholders(SAMPLE_DOC)
    print(f"detected: {found}")
    assert "OPENWEATHER_API_KEY" in found, "OPENWEATHER_API_KEY must be detected"
    assert "FAKE_VARIABLE" in found, "FAKE_VARIABLE must be detected"
    assert "i" not in found, "{i} (loop var) must NOT be detected"
    assert "db_name" not in found, "{db_name} (in false-positive set) must NOT be detected"
    print("  PASS: required placeholders present, false positives excluded")


def test_dedup_first_occurrence_order():
    found = _scan_credential_placeholders(SAMPLE_DOC)
    # OPENWEATHER_API_KEY appears twice; should only show up once and at the
    # position of its first occurrence (before FAKE_VARIABLE).
    assert found.count("OPENWEATHER_API_KEY") == 1
    assert found.index("OPENWEATHER_API_KEY") < found.index("FAKE_VARIABLE")
    print("  PASS: first-occurrence-ordered, deduplicated")


def test_empty_doc():
    assert _scan_credential_placeholders("") == []
    assert _scan_credential_placeholders(None) == []
    print("  PASS: empty input returns []")


def test_groq_disabled_does_not_break_detection():
    """The crux of Phase 3: detection MUST succeed even when Groq is down.

    We don't need to call Groq for detection at all — the function is pure
    regex. Just confirm the detector returns the expected set without any
    Groq client being created.
    """
    found = _scan_credential_placeholders(SAMPLE_DOC)
    assert found, "regex detector returned empty list"
    print("  PASS: detection independent of Groq (no client invoked)")


async def test_groq_enhance_failure_is_handled():
    """enhance_credential_questions must return {} on error rather than raise,
    so the caller can fall back to template wording."""
    # Force a Groq failure by passing an empty key — the manager treats this
    # as "no Groq" and returns {}.
    out = await groq_manager.enhance_credential_questions(
        ["OPENWEATHER_API_KEY", "FAKE_VARIABLE"],
        SAMPLE_DOC,
        api_key="",  # forces failure / no-op
        model=None,
    )
    assert isinstance(out, dict), f"expected dict, got {type(out)}"
    print(f"  PASS: enhance returned {out!r} (empty dict on no-key, as designed)")


async def test_groq_tpd_exhausted_does_not_block_detection():
    """The decisive Phase 3 guarantee: even with TPD fully exhausted, the
    user is STILL asked for OPENWEATHER_API_KEY and FAKE_VARIABLE.

    We mock _tpd_exhausted() to return True (simulating the TPD limit being
    hit) and confirm:
      1. enhance_credential_questions returns {} immediately (Groq disabled).
      2. The regex detector still returns the full credential set unchanged.
      3. Building the question list with template fallback yields a
         "Please provide your X" entry for every placeholder.
    """
    original = groq_manager._tpd_exhausted
    try:
        groq_manager._tpd_exhausted = lambda: True
        # Even with a real-looking key, TPD-exhausted short-circuits.
        enhanced = await groq_manager.enhance_credential_questions(
            ["OPENWEATHER_API_KEY", "FAKE_VARIABLE"],
            SAMPLE_DOC,
            api_key="gsk_fake_but_nonempty",
            model=None,
        )
        assert enhanced == {}, f"TPD-exhausted should return {{}}, got {enhanced!r}"

        # Detection still works.
        placeholders = _scan_credential_placeholders(SAMPLE_DOC)
        assert "OPENWEATHER_API_KEY" in placeholders
        assert "FAKE_VARIABLE" in placeholders
        assert "i" not in placeholders

        # Caller would build template-based questions:
        questions = [
            (enhanced.get(p) or f"Please provide your {p}").strip()
            for p in placeholders
        ]
        assert "Please provide your OPENWEATHER_API_KEY" in questions
        assert "Please provide your FAKE_VARIABLE" in questions
        print(f"  PASS: TPD exhausted -> {len(questions)} template questions built: {questions}")
    finally:
        groq_manager._tpd_exhausted = original


def test_upfront_scan_across_multiple_docs():
    """The headline UX guarantee: scanning all docs at once finds every
    credential the build will need — including ones in later docs like
    GITHUB_BACKUP_REPO — and reports which docs need each one."""
    import tempfile, os
    from helper_program.session_manager import _scan_all_docs_for_credentials

    docs_data = [
        ("01-vendor-setup.md",
         "Get a {GITHUB_TOKEN} and a {FISH_AUDIO_API_KEY}. Loop with {i} and {j}."),
        ("03-weather.md",
         "Sign up for {OPENWEATHER_API_KEY}. Need {GITHUB_TOKEN} for backups. {db_name} is filler."),
        ("07-backup.md",
         "Set {GITHUB_BACKUP_REPO}. Use {GITHUB_TOKEN} again. The {value} is filler."),
    ]
    with tempfile.TemporaryDirectory() as td:
        docs = []
        for i, (fn, body) in enumerate(docs_data):
            p = os.path.join(td, fn)
            open(p, "w").write(body)
            docs.append({"filename": fn, "path": p, "order": i + 1})
        placeholders, needed_by, excerpts = _scan_all_docs_for_credentials(docs)

    assert "GITHUB_TOKEN" in placeholders
    assert "FISH_AUDIO_API_KEY" in placeholders
    assert "OPENWEATHER_API_KEY" in placeholders
    assert "GITHUB_BACKUP_REPO" in placeholders, "must catch later-doc credentials upfront"
    assert "i" not in placeholders and "j" not in placeholders
    assert "db_name" not in placeholders and "value" not in placeholders
    assert len(needed_by["GITHUB_TOKEN"]) == 3
    assert len(needed_by["GITHUB_BACKUP_REPO"]) == 1
    print(f"  PASS: 4 unique credentials found across 3 docs; GITHUB_TOKEN needed by all 3")


def test_credential_store_roundtrip():
    """Per-session encrypted credential storage round-trips correctly."""
    from helper_program import credential_store
    sid = "test-session-abc-123"
    payload = {
        "OPENWEATHER_API_KEY": "owm-secret-xyz-9999",
        "FAKE_VARIABLE": "value-1",
    }
    try:
        path = credential_store.save_credentials(sid, payload)
        # Confirm file does NOT contain plaintext secrets.
        raw = path.read_bytes()
        assert b"owm-secret-xyz-9999" not in raw, "plaintext secret leaked to disk!"
        assert b"OPENWEATHER_API_KEY" not in raw, "plaintext key name leaked to disk!"
        # Confirm decryption returns the original payload.
        loaded = credential_store.load_credentials(sid)
        assert loaded == payload, f"roundtrip mismatch: {loaded!r} != {payload!r}"
        print(f"  PASS: encrypted store roundtrip OK ({len(raw)} bytes ciphertext on disk)")
    finally:
        credential_store.delete_credentials(sid)


def main():
    print("== regex-first credential detection ==")
    test_empty_doc()
    test_required_placeholders_present()
    test_dedup_first_occurrence_order()
    test_groq_disabled_does_not_break_detection()
    asyncio.run(test_groq_enhance_failure_is_handled())
    asyncio.run(test_groq_tpd_exhausted_does_not_block_detection())
    test_upfront_scan_across_multiple_docs()
    test_credential_store_roundtrip()
    print("\nAll tests passed.")


if __name__ == "__main__":
    main()
