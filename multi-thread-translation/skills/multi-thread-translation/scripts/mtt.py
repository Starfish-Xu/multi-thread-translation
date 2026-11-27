from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    try:
        from mttranslation.cli import main
    except ModuleNotFoundError as error:
        requirements = Path(__file__).resolve().parents[1] / "requirements.txt"
        print(f"Missing dependency {error.name}. Install or run with {requirements}.", file=sys.stderr)
        raise SystemExit(2) from None

    raise SystemExit(main())
