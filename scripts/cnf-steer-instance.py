#!/usr/bin/env python3
"""Operator entry point for the standalone R3 steering function instance."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.cnf_functions.steer.steer_instance import main


if __name__ == '__main__':
    raise SystemExit(main())
