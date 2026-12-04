"""Application layer entry point: python -m app <command>."""

import sys

from .cli import main

sys.exit(main(sys.argv[1:]))
