#!/usr/bin/env python3
"""Run the native assurance function worker from its immutable release."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.cnf_functions.assure.assure_instance import main

if __name__ == '__main__':main()
