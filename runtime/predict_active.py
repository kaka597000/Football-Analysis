"""Single-model active prediction and durable publication CLI (WCPP-SHARP-KERNEL-1)."""
import argparse
import json
from pathlib import Path

try:
    from runtime.prediction_engine import (
        ROOT,
        file_sha256,
        object_sha256,
        predict,
        predict_match,
        source_identity,
    )
    from runtime.prediction_service import run
    from runtime.publication import publish
except ModuleNotFoundError:
    from prediction_engine import (
        ROOT,
        file_sha256,
        object_sha256,
        predict,
        predict_match,
        source_identity,
    )
    from prediction_service import run
    from publication import publish


def main():
    p = argparse.ArgumentParser(description='Run WCPP-SHARP-KERNEL-1 prediction and append-only freeze.')
    p.add_argument('fixture', nargs='?')
    p.add_argument('--out', required=True)
    p.add_argument('--freeze-root', default='/workspace/WCPP/forecasts/issued-analyses')
    p.add_argument('--candidate-data-root', type=Path,
                   help='Read optional shadow market and Elo receipts from this local data archive at the fixture cutoff')
    p.add_argument('--stage', choices=['prematch', 'live'], default='prematch')
    p.add_argument(
        '--resume-publication',
        action='store_true',
        help='Resume OUT.publication.json without re-running inference or creating another freeze',
    )
    a = p.parse_args()
    if a.resume_publication:
        publish(None, None, out=a.out, freeze_root=a.freeze_root, resume=True)
        print(a.out)
        return
    if a.stage != 'prematch':
        p.error('live numerical inference is not supported; prematch quotes are required')
    if not a.fixture:
        p.error('fixture is required unless resuming publication')
    fixture = json.loads(Path(a.fixture).read_text(encoding='utf-8'))
    if Path(a.out).exists():
        raise FileExistsError(a.out)
    if a.candidate_data_root is not None:
        if not a.candidate_data_root.is_dir():
            p.error('--candidate-data-root must be a local directory')
        try:
            from runtime.research.candidate_archive_inputs import prepare_candidate_fixture
        except ModuleNotFoundError:
            from research.candidate_archive_inputs import prepare_candidate_fixture
        fixture = prepare_candidate_fixture(fixture, a.candidate_data_root)
    output = run(fixture)
    publish(output, fixture, out=a.out, freeze_root=a.freeze_root, stage=a.stage)
    print(a.out)


if __name__ == '__main__':
    main()
