"""Fake PDF extractor for the fixture web: print the file without its first (marker) line."""

import sys

print(open(sys.argv[1], encoding="utf-8").read().split("\n", 1)[1], end="")
