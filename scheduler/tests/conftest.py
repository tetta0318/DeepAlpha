"""Puts tests/ on sys.path so every test directory imports the shared `support` package."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
