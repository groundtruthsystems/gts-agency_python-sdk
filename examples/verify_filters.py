#!/usr/bin/env python3
"""Manual release check: ``files().list(prefix=, name=)`` against a comand with contract C1 deployed.

Pending under the 0.1.0 release gate; run it once C1 is deployed, before tagging.
Checks, each printed as PASS/FAIL (exit 1 if any fails, 2 if configuration is missing):

1. ``name="*.json"`` returns exactly the ``.json`` entries of the unfiltered listing.
2. A filter on a synthetic marker that matches nothing returns an empty page, not an error.
3. With DEBUG logging captured, the marker never appears in any log line, and at least one
   urllib3 line shows ``?<redacted>``.

Every credential comes from the environment (``AGENCY_AUTH_URL``, ``AGENCY_API_URL``,
``AGENCY_ORG_ID``, ``AGENCY_CLIENT_ID``, ``AGENCY_CLIENT_SECRET``) and is never printed; captured
log text is scanned but never printed either. The org should hold a few files at its root, some
ending in ``.json`` (``examples/quick_files.py`` and a ``.json`` upload will do). Read-only.

Run from the repository root with this checkout installed (``pip install -e .``), so the SDK under
test is the one imported: ``python examples/verify_filters.py``.
"""

import io
import logging
import os
import sys

from agency_sdk.client import AgencyClient, CredentialsSupplier

_REQUIRED_ENV = ("AGENCY_AUTH_URL", "AGENCY_API_URL", "AGENCY_ORG_ID", "AGENCY_CLIENT_ID", "AGENCY_CLIENT_SECRET")
# Synthetic and alphanumeric, so requests' percent-encoding leaves it intact and a log scan cannot pass vacuously.
_MARKER = "SYNTHETICFILTERMARKERZZ7Q"
_PAGE_SIZE = 500


def _check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {label}{f' ({detail})' if detail else ''}")
    return ok


def main() -> int:
    missing = [name for name in _REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        print(f"Missing environment variables: {', '.join(missing)}", file=sys.stderr)
        return 2

    captured = io.StringIO()
    handler = logging.StreamHandler(captured)
    handler.setLevel(logging.DEBUG)
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.DEBUG)

    organisation_id = int(os.environ["AGENCY_ORG_ID"])
    credentials = CredentialsSupplier(
        auth_base_url=os.environ["AGENCY_AUTH_URL"],
        client_id=os.environ["AGENCY_CLIENT_ID"],
        client_secret=os.environ["AGENCY_CLIENT_SECRET"],
    )
    files = AgencyClient(token_supplier=credentials, base_url=os.environ["AGENCY_API_URL"]).files()

    everything = files.list(organisation_id=organisation_id, size=_PAGE_SIZE)
    if everything.page.total > _PAGE_SIZE:
        print(f"Org root has more than {_PAGE_SIZE} entries; use an org with fewer.", file=sys.stderr)
        return 2
    expected_json = sorted(e.name for e in everything.items if e.name.endswith(".json"))
    filtered_json = sorted(
        e.name for e in files.list(organisation_id=organisation_id, size=_PAGE_SIZE, name="*.json").items
    )
    no_match = files.list(organisation_id=organisation_id, prefix=f"{_MARKER}/", name=f"{_MARKER}*")

    log_text = captured.getvalue()
    results = [
        _check(
            "name='*.json' returns exactly the .json entries",
            bool(expected_json) and filtered_json == expected_json,
            f"{len(filtered_json)} returned, {len(expected_json)} expected" if expected_json else "org has no .json",
        ),
        _check(
            "marker filter returns an empty page",
            no_match.items == [] and no_match.page.total == 0,
            f"{len(no_match.items)} items, total {no_match.page.total}",
        ),
        _check(
            "DEBUG logs hold no marker and show ?<redacted>",
            _MARKER not in log_text and "?<redacted>" in log_text,
            f"redacted lines: {log_text.count('?<redacted>')}",
        ),
    ]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
