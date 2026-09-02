"""Backwards-compatible entry point for the original extraction script.

The logic that used to live here now lives in :mod:`app.extract`, where it is
split into readers, a matcher, the repair rules and validation - each testable on
its own.  Running this file still does what it always did, only correctly:

* ``.xls`` is read with ``xlrd`` instead of being handed to ``openpyxl``, which
  rejects the legacy format.  ``american companies.xls`` used to contribute zero
  addresses because that failure was swallowed by a blanket ``except``.
* ``.docx`` has a reader at all, so ``emails-emploi.docx`` is no longer skipped.
* Domains are trimmed against the real IANA TLD list, so
  ``admi.mpt@sampleisp.tnComposants`` becomes ``admi.mpt@sampleisp.tn`` rather than
  being stored with the next column's heading welded on.
* Output records which file each address came from, which the old flat
  ``{"emails": [...]}`` could not.

Run ``mailer extract`` (or ``python -m app.cli extract``) for the full command
with all its options.
"""

from __future__ import annotations

import sys


def main() -> None:
    from app.cli import extract_cmd

    extract_cmd(input_dir=None, save_json=True)


if __name__ == "__main__":
    try:
        main()
    except ImportError as exc:  # pragma: no cover - first-run guidance
        print(f"Missing dependencies: {exc}", file=sys.stderr)
        print("Install them with:  pip install -e .", file=sys.stderr)
        print("Or just run the whole thing with:  docker compose up -d", file=sys.stderr)
        raise SystemExit(1) from exc
