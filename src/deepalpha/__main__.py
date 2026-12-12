"""Launch the CLI without accessing workflow or storage directly."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
