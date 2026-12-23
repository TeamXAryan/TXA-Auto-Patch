from __future__ import annotations

import sys

from interface.dashboard import run_dashboard


def main() -> int:
    try:
        run_dashboard()
        return 0
    except KeyboardInterrupt:
        print("\nInterrupted by user.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
