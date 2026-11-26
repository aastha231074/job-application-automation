"""Hirist recorder; see recorder.py.

  python hirist/record.py login | apply | screening JOB_ID [JOB_ID…]
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from recorder import JWT, main  # noqa: E402  (JWT is reused by scripts that scrub recordings)

if __name__ == "__main__":
    main("hirist", sys.argv[1] if len(sys.argv) > 1 else "", sys.argv[2:])
