"""Compatibility import and CLI for the Phase 1 feature pipeline."""

from pathlib import Path
import sys

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from runtime.research_program.kpi_feature_pipeline import *  # noqa: F403


if __name__ == '__main__':
    main()  # noqa: F405
