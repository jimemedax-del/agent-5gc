#!/usr/bin/env python3
"""Operator entry point for the deployed R3 identification instance."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.cnf_functions.identify.identify_instance import main


if __name__ == '__main__':
    raise SystemExit(main())
