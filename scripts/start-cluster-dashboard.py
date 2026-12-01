#!/usr/bin/env python3
"""Compatibility entry for the packaged dashboard launcher."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.cluster_dashboard.launcher import main

if __name__ == '__main__':
    raise SystemExit(main())
