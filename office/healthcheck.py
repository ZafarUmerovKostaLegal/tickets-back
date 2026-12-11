"""Docker healthcheck: every enabled office module must answer /health on its port."""

from __future__ import annotations

import sys
import urllib.request

from office.modules import PORTS, enabled_modules


def main() -> int:
    bad = []
    for name in enabled_modules():
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORTS[name]}/health", timeout=5)  # noqa: S310 — fixed local URL
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{name}: {exc}")
    if bad:
        print("; ".join(bad))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
