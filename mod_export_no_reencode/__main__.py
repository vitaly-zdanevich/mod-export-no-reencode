"""Allow running with `python3 -m mod_export_no_reencode`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
