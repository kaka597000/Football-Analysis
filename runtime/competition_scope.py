"""Open regulation-90 eligibility check with priority-scope and domain tagging.

Any fixture with valid identity fields and 90-minute regulation scope is eligible
for WCPP-SHARP-KERNEL-1 prediction when valid two-market pre-match quotes exist.
The 20 competitions in configs/analysis-scope.json are retained as a priority
tagging list (`in_primary_scope`) rather than a hard prediction gate.
"""
import json
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[1] / 'configs/analysis-scope.json'
BIG5_CODES = frozenset({'eng.1', 'esp.1', 'ger.1', 'ita.1', 'fra.1'})


def policy():
    value = json.loads(CONFIG.read_text(encoding='utf-8'))
    codes = [r['code'] for r in value['competitions']]
    expected = value.get('expected_competition_count')
    if type(expected) is not int or expected <= 0:
        raise ValueError('positive configured competition count required')
    if (any(not isinstance(code, str) or not code.strip() for code in codes)
            or len(codes) != expected or len(set(codes)) != expected):
        raise ValueError(f'exactly {expected} unique competition identities required')
    return value


def primary_scope_codes():
    return {r['code'] for r in policy()['competitions']}


def competition_code(item):
    """Extract and validate competition code from cohort/competition fields."""
    if not isinstance(item, dict):
        return None
    cohort = item.get('cohort', '')
    if not isinstance(cohort, str):
        return None
    if 'competition' in item and not isinstance(item['competition'], str):
        return None
    comp = item.get('competition')
    cohort_code = cohort.split(':', 1)[0].strip() if cohort.strip() else ''
    comp_code = comp.strip() if isinstance(comp, str) and comp.strip() else ''
    if cohort_code and comp_code and comp_code != cohort_code:
        return None
    return comp_code or cohort_code or None


def permitted(item):
    """Basic structural & regulation-90 eligibility check (no competition whitelist block)."""
    if not isinstance(item, dict):
        return False
    cohort = item.get('cohort', '')
    if not isinstance(cohort, str):
        return False
    if 'competition' in item and not isinstance(item['competition'], str):
        return False
    if cohort.strip() and 'competition' in item and item['competition'].strip():
        if item['competition'].strip() != cohort.split(':', 1)[0].strip():
            return False
    if item.get('score_basis') not in (None, 'regulation_90'):
        return False
    return True


def require(item):
    if not permitted(item):
        raise ValueError('invalid fixture identity or non-regulation-90 score basis')
    return item


def in_primary_scope(item):
    """Return True if fixture belongs to the 20 priority competitions in analysis-scope.json."""
    if not permitted(item):
        return False
    code = competition_code(item)
    return bool(code and code in primary_scope_codes())


def calibration_domain(item):
    """Classify fixture into 'in_domain_big5' vs 'ood_transfer' for review bucketing."""
    code = competition_code(item)
    return 'in_domain_big5' if code in BIG5_CODES else 'ood_transfer'


def classify_scope(item):
    """Return structured scope and calibration domain metadata for audit and review."""
    code = competition_code(item)
    return {
        'competition': code,
        'in_primary_scope': bool(code and code in primary_scope_codes()),
        'calibration_domain': 'in_domain_big5' if code in BIG5_CODES else 'ood_transfer',
    }


def inventory(registry=None):
    """Report priority-scope coverage for the unified single-model architecture."""
    codes = sorted(primary_scope_codes())
    if registry is None:
        return {
            'scope_count': len(codes),
            'primary_competitions': codes,
            'open_regulation_90': True,
            'active_model': 'WCPP-SHARP-KERNEL-1',
            'missing_competitions': [],
        }
    models = registry.get('models') or {}
    in_primary = [k for k in models if in_primary_scope({'cohort': k})]
    return {
        'scope_count': len(codes),
        'primary_competitions': codes,
        'open_regulation_90': True,
        'active_model': 'WCPP-SHARP-KERNEL-1',
        'retained_active_routes': in_primary,
        'historical_only_routes': [k for k in models if k not in in_primary],
        'missing_competitions': [],
        'registry_modified': False,
    }
