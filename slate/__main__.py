"""Allow running as `python3 -m slate`."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
