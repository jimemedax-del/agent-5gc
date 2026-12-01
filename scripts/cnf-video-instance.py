#!/usr/bin/env python3
"""Start or initialize the R3 bounded edge video-processing instance."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.cnf_functions.video.video_instance import main

if __name__ == '__main__':
    main()
