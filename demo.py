#!/usr/bin/env python
"""Quick start: build and plot an implied-volatility surface.

Run with:

    uv run python demo.py

or pass a ticker / cap the number of expiries:

    uv run python demo.py SPY --max-expiries 12
"""

import sys

from vol_surface import main

if __name__ == "__main__":
    main(sys.argv[1:])
