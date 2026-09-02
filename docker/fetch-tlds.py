"""Refresh the vendored IANA TLD list at image build time.

A separate file rather than an inline ``python -c``: the previous version was a
multi-line shell-quoted one-liner, which is both unreadable and easy to get
subtly wrong. Exits non-zero on any problem so the Dockerfile keeps the vendored
copy instead of shipping a truncated one.
"""

from __future__ import annotations

import sys
import urllib.request

URL = "https://data.iana.org/TLD/tlds-alpha-by-domain.txt"
TIMEOUT_SECONDS = 20

#: Well under the real count (~1,400); a shorter list means a bad download.
MIN_EXPECTED = 500


def main(destination: str) -> int:
    try:
        raw = urllib.request.urlopen(URL, timeout=TIMEOUT_SECONDS).read().decode("ascii")
    except Exception as exc:  # noqa: BLE001 - any failure means keep the vendored list
        print(f"fetch failed: {exc}", file=sys.stderr)
        return 1

    tlds = sorted(
        line.strip().lower()
        for line in raw.splitlines()
        if line.strip() and not line.startswith("#") and not line.lower().startswith("xn--")
    )
    if len(tlds) < MIN_EXPECTED:
        print(f"only {len(tlds)} TLDs returned; refusing to overwrite", file=sys.stderr)
        return 1

    with open(destination, "w", encoding="ascii") as handle:
        handle.write("\n".join(tlds) + "\n")
    print(f"wrote {len(tlds)} TLDs to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
