#!/usr/bin/env python3
"""CLI entrypoint for A-share ETF portfolio monitor."""

import sys

from etf_monitor.cli import main

if __name__ == "__main__":
    sys.exit(main())
