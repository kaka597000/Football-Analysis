"""CLI entrypoint for WCPP append-only freeze archiving and post-match bucketed review."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'runtime') not in sys.path:
    sys.path.insert(0, str(ROOT / 'runtime'))

from runtime.research.freeze_archive_review import main


if __name__ == '__main__':
    raise SystemExit(main())
