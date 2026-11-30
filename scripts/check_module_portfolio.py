"""Check the single-model module portfolio and priority scope configuration."""
import argparse
import json
from pathlib import Path

from runtime.competition_scope import CONFIG, inventory, policy


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'configs/module-portfolio.json'


def check(manifest):
    roots = [item['path'] for item in manifest['modules']]
    if len(set(roots)) != len(roots):
        raise ValueError('duplicate module group')

    errors = []
    for item in manifest['modules'] + manifest.get('candidates', []):
        if item['status'] not in manifest['states']:
            errors.append(f"unrecognized status: {item['status']}")
    for root in roots:
        if not (ROOT / root).exists():
            errors.append(f"missing module group: {root}")

    sources = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / 'runtime').rglob('*.py')
        if not path.name.startswith('test_')
    )
    for source in sources:
        if not any(source == root or source.startswith(root + '/') for root in roots):
            errors.append(f"unclassified source: {source}")

    if ROOT / manifest['routing']['scope_path'] != CONFIG:
        errors.append('inventory must refer to the priority scope config')

    scope_cfg = policy()
    gap_codes = [c['code'] for c in scope_cfg['competitions'] if c.get('active_route_gap')]
    if gap_codes:
        errors.append(f"unexpected active_route_gap entries: {gap_codes}")

    scope = inventory()
    expected = manifest['routing']['single_model_coverage']
    if scope['scope_count'] != expected['scope_count']:
        errors.append('priority scope count differs from manifest')
    if scope['active_model'] != expected['version']:
        errors.append('active model version differs from manifest')
    if sorted(scope['missing_competitions']) != sorted(expected['missing_competitions']):
        errors.append('missing competitions differ from manifest')

    active_cfg = manifest.get('active_model') or {}
    engine_rel = active_cfg.get('engine')
    if not engine_rel or not (ROOT / engine_rel).is_file():
        errors.append(f"missing active model engine: {engine_rel}")

    return {
        'active_model': scope['active_model'],
        'module_groups': len(roots),
        'runtime_sources': len(sources),
        'scope_count': scope['scope_count'],
        'open_regulation_90': scope['open_regulation_90'],
        'missing_competitions': scope['missing_competitions'],
        'errors': errors,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    report = check(json.loads(MANIFEST.read_text(encoding='utf-8')))
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return bool(report['errors'])


if __name__ == '__main__':
    raise SystemExit(main())
