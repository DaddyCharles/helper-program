"""Helper Program — autonomous overnight build orchestrator.

The HELPER_PROGRAM_VERSION constant is stamped on each session record
when it's created (see db.create_session) and surfaced via /health and
/version so the dashboard footer can display it. Bump the patch component
on every behaviour-affecting change so old session records remain
attributable to the version that built them.
"""

HELPER_PROGRAM_VERSION = "1.0.0"
