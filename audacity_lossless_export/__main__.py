"""Allow running with `python3 -m audacity_lossless_export`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
