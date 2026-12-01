#!/usr/bin/env python3
"""Compatibility entry for the Agent's integrated video verification module."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.cnf_agent.orchestrator.video_verification import main

if __name__ == '__main__':
    main()
