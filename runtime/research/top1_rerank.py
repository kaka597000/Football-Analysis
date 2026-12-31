"""Read-only Top1 exact-score independent re-ranking within A_baseline's D1 top3.

Strictly orthogonal shadow arm (F_top1_rerank):
- Operates solely on A_baseline's three distinct D1 candidate scores:
  ``set(arm['top3']) == set(baseline['top3'])`` and ``arm['primary'] == arm['top3'][0]``.
- Never modifies WDL, Asian total direction, probabilities, or the active C1 matrix.
- Requires PR-D 60-minute freshness & bilateral verification plus >= 2 independent
  qualified bookmakers per participating signal; falls back cleanly to A_baseline
  when no signal meets the admission threshold.
"""
from collections import defaultdict
from copy import deepcopy
import json
import math
import re
import statistics

import numpy as np

try:
    from runtime.quote_contract import canonical_bookmaker
except ModuleNotFoundError:
    from quote_contract import canonical_bookmaker

from .alert_aware_top3 import valid_top3
from .score_distribution_audit import parse_score
from .score_market_features import sharp_bookmaker_family


TOP1_RERANK_ARM = 'F_top1_rerank'
MIN_BOOKMAKER_COUNT = 2
SIGNAL_TILT_CAP = 0.25
# G_top3_matrix_expansion imports SIGNAL_WEIGHT directly. Keep its matrix weight frozen.
SIGNAL_WEIGHT = 0.50
RERANK_SIGNAL_WEIGHT = 1.00
MIN_RERANK_LOG_MARGIN = 0.00
# (signal_weight, min_rerank_log_margin, signal_tilt_cap) for deterministic F replay.
APPROVED_RERANK_PARAM_PROFILES = frozenset({
    (0.50, 0.05, 0.25),
    (1.00, 0.00, 0.25),
})
CORRECT_SCORE_MAX_DISPERSION = 0.35
PROBABILITY_FLOOR = 1e-12
MARGIN_TOLERANCE = 1e-12
_REGIONAL_CHANNEL_SUFFIX_RE = re.compile(
    r'(?:(?:[_\-\s]+)(?:ex|sb|exchange|sportsbook))?'
    r'(?:[_\-\s]+)(?:uk|eu|us2?|au|ie|fr|de|es|it|se|nl)$',
    re.IGNORECASE,
)


def _bookmaker_family(bookmaker):
    """Collapse multi-region/multi-channel bookmaker keys to one independent bookmaker family."""
    if not isinstance(bookmaker, str) or not bookmaker.strip():
        return None
    sharp = sharp_bookmaker_family(bookmaker)
    if sharp is not None:
        return sharp
    norm = canonical_bookmaker(bookmaker).strip().casefold()
    if not norm:
        norm = bookmaker.strip().casefold()
    stripped = _REGIONAL_CHANNEL_SUFFIX_RE.sub('', norm).strip(' _-')
    return stripped or norm


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _clip(value, cap=SIGNAL_TILT_CAP):
    return max(-cap, min(cap, float(value)))


def _score_market_evidence_summary(score_features, *, skipped_signals=None, signal_details=None):
    """Build a compact, JSON-native evidence summary strictly scoped to the 3 score markets."""
    sf = score_features if isinstance(score_features, dict) else {}
    markets = {}
    for key in ('btts', 'alternate_totals', 'correct_score'):
        sec = sf.get(key) if isinstance(sf.get(key), dict) else {}
        status = sec.get('status') if isinstance(sec.get('status'), str) else 'UNAVAILABLE'
        reason = sec.get('reason') if isinstance(sec.get('reason'), str) else (None if status == 'AVAILABLE' else 'NOT_REQUESTED')
        book_count = sec.get('qualified_book_count', sec.get('book_count', 0))
        entry = {
            'status': status,
            'reason': reason,
            'source_provider': sec.get('source_provider'),
            'bookmaker_count': int(book_count) if isinstance(book_count, int) and not isinstance(book_count, bool) else 0,
            'sharp_book_count': int(sec.get('sharp_book_count', 0))
            if isinstance(sec.get('sharp_book_count'), int) and not isinstance(sec.get('sharp_book_count'), bool) else 0,
            'lag_minutes': sec.get('lag_minutes'),
        }
        if key == 'alternate_totals' and status == 'AVAILABLE':
            entry['monotonicity_ok'] = sec.get('monotonicity_ok')
            entry['bilateral_line_count'] = sec.get('bilateral_line_count', 0)
        if key == 'correct_score' and status == 'AVAILABLE':
            entry['shared_cell_count'] = sec.get('shared_cell_count', 0)
            entry['median_inverse_odds_sum'] = sec.get('median_inverse_odds_sum')
            if sec.get('dispersion') is not None:
                entry['dispersion'] = sec.get('dispersion')
        quotes = sec.get('quotes')
        if isinstance(quotes, list) and quotes:
            shas = sorted({q['source_sha256'] for q in quotes if isinstance(q, dict) and isinstance(q.get('source_sha256'), str)})
            if shas:
                entry['source_sha256s'] = shas
        elif key == 'correct_score' and isinstance(sec.get('book_cell_odds'), dict):
            sha_set = set()
            raw_sha_set = set()
            for info in sec['book_cell_odds'].values():
                if not isinstance(info, dict):
                    continue
                if isinstance(info.get('source_sha256'), str):
                    sha_set.add(info['source_sha256'])
                if isinstance(info.get('source_sha256s'), list):
                    for s in info['source_sha256s']:
                        if isinstance(s, str):
                            sha_set.add(s)
                if isinstance(info.get('raw_response_sha256'), str):
                    raw_sha_set.add(info['raw_response_sha256'])
                if isinstance(info.get('raw_response_sha256s'), list):
                    for s in info['raw_response_sha256s']:
                        if isinstance(s, str):
                            raw_sha_set.add(s)
            shas = sorted(sha_set)
            if shas:
                entry['source_sha256s'] = shas
            raw_shas = sorted(raw_sha_set)
            if raw_shas:
                entry['raw_response_sha256s'] = raw_shas
        markets[key] = entry
    summary = {'markets': markets}
    if skipped_signals:
        summary['skipped_signals'] = skipped_signals
    if signal_details:
        summary['signal_details'] = signal_details
    return json.loads(json.dumps(summary, allow_nan=False))


def _evaluate_btts_signal(matrix, coords, top3_parsed, btts, *, signal_tilt_cap):
    """Return ``(tilts_by_score | None, skip_reason | None, detail_dict | None)``."""
    if not isinstance(btts, dict):
        return None, 'NOT_REQUESTED', None
    if btts.get('status') != 'AVAILABLE':
        reason = btts.get('reason')
        return None, reason if isinstance(reason, str) and reason else 'FEATURE_UNAVAILABLE', None
    book_count = btts.get('qualified_book_count')
    quotes = btts.get('quotes')
    by_family = defaultdict(list)
    if isinstance(quotes, list):
        for q in quotes:
            if not isinstance(q, dict):
                continue
            fam = _bookmaker_family(q.get('bookmaker'))
            if fam is None:
                continue
            p_y = q.get('p_yes')
            by_family[fam].append(float(p_y) if _finite(p_y) and 0.0 < p_y < 1.0 else None)
    if (not isinstance(book_count, int) or isinstance(book_count, bool)
            or book_count < MIN_BOOKMAKER_COUNT or len(by_family) < MIN_BOOKMAKER_COUNT):
        return None, 'INSUFFICIENT_BOOKMAKERS', {
            'bookmaker_family_count': len(by_family),
            'bookmaker_families': sorted(by_family),
        }

    # Family-level aggregation prevents one multi-channel brand from double-weighting consensus
    fam_p_yes = []
    for fam, vals in sorted(by_family.items()):
        valid_vals = [v for v in vals if v is not None]
        if valid_vals:
            fam_p_yes.append(float(statistics.median(valid_vals)))
    if len(fam_p_yes) == len(by_family):
        p_mkt_yes = float(statistics.median(fam_p_yes))
        p_mkt_no = 1.0 - p_mkt_yes
    else:
        p_mkt_yes = btts.get('p_yes')
        p_mkt_no = btts.get('p_no')
    if not (_finite(p_mkt_yes) and _finite(p_mkt_no) and 0.0 < p_mkt_yes < 1.0 and 0.0 < p_mkt_no < 1.0):
        return None, 'INVALID_SIGNAL_VALUES', None

    home_idx, away_idx = coords
    p_c1_yes = float(np.sum(matrix[(home_idx >= 1) & (away_idx >= 1)]))
    p_c1_no = float(np.sum(matrix[(home_idx == 0) | (away_idx == 0)]))
    if p_c1_yes <= PROBABILITY_FLOOR or p_c1_no <= PROBABILITY_FLOOR:
        return None, 'DEGENERATE_C1_BTTS_SUPPORT', None

    tilts = {}
    for score_str, (h, a) in top3_parsed:
        is_btts = h >= 1 and a >= 1
        ratio = (p_mkt_yes / p_c1_yes) if is_btts else (p_mkt_no / p_c1_no)
        tilts[score_str] = _clip(math.log(ratio), cap=signal_tilt_cap)
    detail = {
        'bookmaker_count': len(by_family),
        'bookmaker_family_count': len(by_family),
        'bookmaker_families': sorted(by_family),
        'p_mkt_yes': round(float(p_mkt_yes), 6),
        'p_c1_yes': round(p_c1_yes, 6),
    }
    return tilts, None, detail


def _evaluate_alternate_totals_signal(matrix, coords, top3_parsed, alt, *, signal_tilt_cap):
    """Return ``(tilts_by_score | None, skip_reason | None, detail_dict | None)``."""
    if not isinstance(alt, dict):
        return None, 'NOT_REQUESTED', None
    if alt.get('status') != 'AVAILABLE':
        reason = alt.get('reason')
        return None, reason if isinstance(reason, str) and reason else 'FEATURE_UNAVAILABLE', None
    book_count = alt.get('qualified_book_count')
    if not isinstance(book_count, int) or isinstance(book_count, bool) or book_count < MIN_BOOKMAKER_COUNT:
        return None, 'INSUFFICIENT_BOOKMAKERS', {'bookmaker_family_count': 0}
    if alt.get('monotonicity_ok') is False:
        return None, 'MONOTONICITY_VIOLATION', None

    lines = alt.get('lines')
    if not isinstance(lines, list) or not lines:
        return None, 'NO_VALID_LINES', None

    # Build per-line family map from verified quotes (and line-level book lists)
    quotes_by_line = defaultdict(lambda: defaultdict(list))
    market_families = set()
    raw_quotes = alt.get('quotes')
    if isinstance(raw_quotes, list):
        for q in raw_quotes:
            if not isinstance(q, dict):
                continue
            fam = _bookmaker_family(q.get('bookmaker'))
            lv = q.get('line')
            if fam is None:
                continue
            market_families.add(fam)
            if _finite(lv) and lv > 0 and (4.0 * float(lv)).is_integer():
                p_ov = q.get('p_over')
                quotes_by_line[float(lv)][fam].append(
                    float(p_ov) if _finite(p_ov) and 0.0 < p_ov < 1.0 else None
                )
    for entry in lines:
        if isinstance(entry, dict) and isinstance(entry.get('books'), list):
            for bk in entry['books']:
                fam = _bookmaker_family(bk)
                if fam is not None:
                    market_families.add(fam)

    if len(market_families) < MIN_BOOKMAKER_COUNT:
        return None, 'INSUFFICIENT_BOOKMAKERS', {
            'bookmaker_family_count': len(market_families),
            'bookmaker_families': sorted(market_families),
        }

    home_idx, away_idx = coords
    total_goals = home_idx + away_idx
    dual_lines = []
    skipped_single_family_lines = []
    for entry in lines:
        if not isinstance(entry, dict):
            continue
        line_val = entry.get('line')
        p_over = entry.get('p_over')
        p_under = entry.get('p_under')
        if (not _finite(line_val) or line_val <= 0 or not (4.0 * float(line_val)).is_integer()
                or not _finite(p_over) or not _finite(p_under)
                or not (0.0 < p_over < 1.0) or not (0.0 < p_under < 1.0)):
            continue
        lv = float(line_val)

        # Strictly require >= 2 independent bookmaker families on THIS specific line
        fam_map = quotes_by_line.get(lv)
        line_families = set(fam_map.keys()) if fam_map else set()
        if isinstance(entry.get('books'), list):
            for bk in entry['books']:
                fam = _bookmaker_family(bk)
                if fam is not None:
                    line_families.add(fam)
        if len(line_families) < MIN_BOOKMAKER_COUNT:
            skipped_single_family_lines.append(lv)
            continue

        # Deduplicate multi-channel brands per family when per-quote p_over is available
        if fam_map and len(fam_map) >= MIN_BOOKMAKER_COUNT:
            fam_overs = []
            for fam, vals in sorted(fam_map.items()):
                valid_vals = [v for v in vals if v is not None]
                if valid_vals:
                    fam_overs.append(float(statistics.median(valid_vals)))
            if len(fam_overs) == len(fam_map):
                p_mkt_over = float(statistics.median(fam_overs))
                p_mkt_under = 1.0 - p_mkt_over
            else:
                p_mkt_over, p_mkt_under = float(p_over), float(p_under)
        else:
            p_mkt_over, p_mkt_under = float(p_over), float(p_under)

        legs = (lv,) if (lv * 2.0).is_integer() else (lv - 0.25, lv + 0.25)
        net_stake = sum(np.sign(total_goals - leg) for leg in legs) / len(legs)
        win_stake = float(np.sum(matrix * np.maximum(net_stake, 0.0)))
        lose_stake = float(np.sum(matrix * np.maximum(-net_stake, 0.0)))
        if win_stake <= PROBABILITY_FLOOR or lose_stake <= PROBABILITY_FLOOR:
            continue
        p_c1_over = win_stake / (win_stake + lose_stake)
        p_c1_under = 1.0 - p_c1_over
        if p_c1_over <= PROBABILITY_FLOOR or p_c1_under <= PROBABILITY_FLOOR:
            continue
        dual_lines.append((lv, legs, p_mkt_over, p_mkt_under, p_c1_over, p_c1_under, sorted(line_families)))

    if not dual_lines:
        return None, 'INSUFFICIENT_DUAL_BOOK_LINES', {
            'total_lines': len(lines),
            'bookmaker_family_count': len(market_families),
            'skipped_single_family_lines': skipped_single_family_lines,
        }

    tilts = {}
    for score_str, (h, a) in top3_parsed:
        g = h + a
        contribs = []
        for _lv, legs, p_mkt_over, p_mkt_under, p_c1_over, p_c1_under, _fams in dual_lines:
            cell_stake = sum(math.copysign(1.0, g - leg) if g != leg else 0.0 for leg in legs) / len(legs)
            if cell_stake > 0.0:
                contribs.append(cell_stake * math.log(p_mkt_over / p_c1_over))
            elif cell_stake < 0.0:
                contribs.append((-cell_stake) * math.log(p_mkt_under / p_c1_under))
            else:
                contribs.append(0.0)
        mean_val = sum(contribs) / len(contribs)
        tilts[score_str] = _clip(mean_val, cap=signal_tilt_cap)

    detail = {
        'bookmaker_count': len(market_families),
        'bookmaker_family_count': len(market_families),
        'bookmaker_families': sorted(market_families),
        'dual_book_lines': [item[0] for item in dual_lines],
        'dual_book_line_count': len(dual_lines),
        'skipped_single_family_lines': skipped_single_family_lines,
    }
    return tilts, None, detail


def _evaluate_correct_score_signal(matrix, top3_parsed, cs, *, signal_tilt_cap):
    """Return ``(tilts_by_score | None, skip_reason | None, detail_dict | None)``."""
    if not isinstance(cs, dict):
        return None, 'NOT_REQUESTED', None
    if cs.get('status') != 'AVAILABLE':
        reason = cs.get('reason')
        return None, reason if isinstance(reason, str) and reason else 'FEATURE_UNAVAILABLE', None
    book_count = cs.get('book_count')
    book_cell_odds = cs.get('book_cell_odds')
    all_families = {
        _bookmaker_family(bk) for bk in (book_cell_odds or {}) if _bookmaker_family(bk) is not None
    } if isinstance(book_cell_odds, dict) else set()
    if (not isinstance(book_count, int) or isinstance(book_count, bool)
            or book_count < MIN_BOOKMAKER_COUNT or not isinstance(book_cell_odds, dict)
            or len(all_families) < MIN_BOOKMAKER_COUNT):
        return None, 'INSUFFICIENT_BOOKMAKERS', {
            'bookmaker_family_count': len(all_families),
            'bookmaker_families': sorted(all_families),
        }

    s0_str, (h0, a0) = top3_parsed[0]
    p_c1_s0 = float(matrix[h0, a0])
    s0_cell = f'{h0}:{a0}'
    if p_c1_s0 <= PROBABILITY_FLOOR:
        return None, 'DEGENERATE_C1_PRIMARY', None

    tilts = {s0_str: 0.0}
    per_candidate = {}
    used_any = False
    candidate_skip_reasons = []

    for sk_str, (hk, ak) in top3_parsed[1:]:
        p_c1_sk = float(matrix[hk, ak])
        sk_cell = f'{hk}:{ak}'
        if p_c1_sk <= PROBABILITY_FLOOR:
            tilts[sk_str] = 0.0
            per_candidate[sk_str] = {'status': 'SKIPPED', 'reason': 'DEGENERATE_C1_CANDIDATE'}
            candidate_skip_reasons.append('DEGENERATE_C1_CANDIDATE')
            continue
        c1_log_ratio = math.log(p_c1_sk / p_c1_s0)
        deltas_by_family = defaultdict(list)
        for bk, bk_info in sorted(book_cell_odds.items()):
            fam = _bookmaker_family(bk)
            if fam is None or not isinstance(bk_info, dict):
                continue
            cells = bk_info.get('cells')
            if not isinstance(cells, dict):
                continue
            odd_s0 = cells.get(s0_cell)
            odd_sk = cells.get(sk_cell)
            if _finite(odd_s0) and _finite(odd_sk) and odd_s0 > 1.0 and odd_sk > 1.0:
                # Same bookmaker, same verified snapshot update clock -> no full-grid normalization!
                delta = math.log(float(odd_s0) / float(odd_sk)) - c1_log_ratio
                deltas_by_family[fam].append(delta)

        # Collapse multi-channel quotes within each family by intra-family median first
        contributing_families = sorted(deltas_by_family)
        family_deltas = [float(statistics.median(deltas_by_family[fam])) for fam in contributing_families]
        if len(family_deltas) < MIN_BOOKMAKER_COUNT:
            tilts[sk_str] = 0.0
            per_candidate[sk_str] = {
                'status': 'SKIPPED',
                'reason': 'INSUFFICIENT_SHARED_BOOKS',
                'bookmaker_family_count': len(family_deltas),
                'bookmaker_families': contributing_families,
            }
            candidate_skip_reasons.append('INSUFFICIENT_SHARED_BOOKS')
            continue

        dispersion = max(family_deltas) - min(family_deltas)
        if dispersion > CORRECT_SCORE_MAX_DISPERSION + MARGIN_TOLERANCE:
            tilts[sk_str] = 0.0
            per_candidate[sk_str] = {
                'status': 'SKIPPED',
                'reason': 'HIGH_BOOKMAKER_DISPERSION',
                'bookmaker_family_count': len(family_deltas),
                'bookmaker_families': contributing_families,
                'dispersion': round(dispersion, 6),
                'max_dispersion': CORRECT_SCORE_MAX_DISPERSION,
            }
            candidate_skip_reasons.append('HIGH_BOOKMAKER_DISPERSION')
            continue

        med = float(statistics.median(family_deltas))
        tilts[sk_str] = _clip(med, cap=signal_tilt_cap)
        used_any = True
        per_candidate[sk_str] = {
            'status': 'USED',
            'bookmaker_family_count': len(family_deltas),
            'bookmaker_families': contributing_families,
            'raw_median_delta': round(med, 6),
            'clipped_tilt': round(tilts[sk_str], 6),
            'dispersion': round(dispersion, 6),
        }

    if not used_any:
        reason = (
            'HIGH_BOOKMAKER_DISPERSION' if 'HIGH_BOOKMAKER_DISPERSION' in candidate_skip_reasons
            else candidate_skip_reasons[0] if candidate_skip_reasons
            else 'INSUFFICIENT_SHARED_BOOKS'
        )
        return None, reason, {'per_candidate': per_candidate}

    return tilts, None, {
        'bookmaker_count': len(all_families),
        'bookmaker_family_count': len(all_families),
        'bookmaker_families': sorted(all_families),
        'per_candidate': per_candidate,
    }


def _select_fallback_reason(skipped_signals):
    reasons = set(skipped_signals.values())
    priority = (
        'STALE_OVER_60M',
        'INSUFFICIENT_BOOKMAKERS',
        'INSUFFICIENT_DUAL_BOOK_LINES',
        'INSUFFICIENT_SHARED_BOOKS',
        'HIGH_BOOKMAKER_DISPERSION',
        'MONOTONICITY_VIOLATION',
        'ONE_SIDED_ONLY',
        'IDENTITY_CONFLICT',
        'MISSING_RECEIPT',
        'MARKET_NOT_OPEN',
    )
    for code in priority:
        if code in reasons:
            if code in ('INSUFFICIENT_DUAL_BOOK_LINES', 'INSUFFICIENT_SHARED_BOOKS'):
                return 'INSUFFICIENT_BOOKMAKERS'
            return code
    return 'NO_ELIGIBLE_SCORE_MARKET_SIGNALS'


def rerank_top1_candidates(
    matrix, top3, score_features, *, signal_weight=RERANK_SIGNAL_WEIGHT,
    min_rerank_log_margin=MIN_RERANK_LOG_MARGIN, signal_tilt_cap=SIGNAL_TILT_CAP,
):
    """Deterministically evaluate orthogonal score-market signals to rerank Top1 within D1 top3."""
    if not isinstance(matrix, np.ndarray) or matrix.ndim != 2:
        raise ValueError('INVALID_C1_MATRIX')
    if not isinstance(top3, list) or len(top3) != 3 or not valid_top3(top3, primary=top3[0], matrix_shape=matrix.shape):
        raise ValueError('INVALID_D1_TOP3')
    top3_parsed = [(score, parse_score(score)) for score in top3]
    if any(float(matrix[h, a]) <= PROBABILITY_FLOOR for _s, (h, a) in top3_parsed):
        raise ValueError('INVALID_D1_TOP3')

    sf = score_features if isinstance(score_features, dict) else {}
    coords = np.indices(matrix.shape)

    tilts_by_signal = {}
    skipped_signals = {}
    signal_details = {}

    for sig_name, evaluator, args in (
        ('btts', _evaluate_btts_signal, (matrix, coords, top3_parsed)),
        ('alternate_totals', _evaluate_alternate_totals_signal, (matrix, coords, top3_parsed)),
        ('correct_score', _evaluate_correct_score_signal, (matrix, top3_parsed)),
    ):
        tilts, skip_reason, detail = evaluator(*args, sf.get(sig_name), signal_tilt_cap=signal_tilt_cap)
        if tilts is not None:
            tilts_by_signal[sig_name] = tilts
            if detail is not None:
                signal_details[sig_name] = detail
        else:
            skipped_signals[sig_name] = skip_reason or 'NOT_REQUESTED'
            if detail is not None:
                signal_details[sig_name] = detail

    signals_used = sorted(tilts_by_signal.keys())
    evidence = _score_market_evidence_summary(sf, skipped_signals=skipped_signals, signal_details=signal_details)

    if not signals_used:
        return {
            'eligible': False,
            'reason': _select_fallback_reason(skipped_signals),
            'signals_used': [],
            'skipped_signals': skipped_signals,
            'evidence': evidence,
        }

    s0 = top3[0]
    scored = []
    score_map = {}
    for orig_idx, (score_str, (h, a)) in enumerate(top3_parsed):
        c1_prob = float(matrix[h, a])
        base_log = math.log(c1_prob)
        sig_tilts = {sig: float(tilts_by_signal[sig][score_str]) for sig in signals_used}
        weighted_adj = sum(signal_weight * val for val in sig_tilts.values())
        final_score = base_log + weighted_adj
        score_map[score_str] = final_score
        scored.append((orig_idx, score_str, c1_prob, base_log, sig_tilts, weighted_adj, final_score))

    s0_final = score_map[s0]
    candidate_scores = [
        {
            'score': score_str,
            'c1_probability': round(c1_prob, 8),
            'base_log_prob': round(base_log, 8),
            'signal_tilts': {sig: round(val, 8) for sig, val in sig_tilts.items()},
            'weighted_adjustment': round(weighted_adj, 8),
            'final_score': round(final_score, 8),
            'margin_vs_baseline_primary': round(final_score - s0_final, 8),
        }
        for _idx, score_str, c1_prob, base_log, sig_tilts, weighted_adj, final_score in scored
    ]

    # Deterministic comparison of alternatives s1, s2 against baseline primary s0
    alternatives = scored[1:]
    best_alt = max(alternatives, key=lambda item: (item[6], item[2], -item[0]))
    best_alt_score_str = best_alt[1]
    best_alt_margin = best_alt[6] - s0_final

    if best_alt_margin >= min_rerank_log_margin - MARGIN_TOLERANCE:
        new_top3 = [best_alt_score_str] + [s for s in top3 if s != best_alt_score_str]
        rerank_applied = True
        changed_primary = True
    else:
        new_top3 = list(top3)
        rerank_applied = False
        changed_primary = False

    return {
        'eligible': True,
        'reason': None,
        'primary': new_top3[0],
        'top3': new_top3,
        'rerank_applied': rerank_applied,
        'changed_primary': changed_primary,
        'best_alternative_margin': round(best_alt_margin, 8),
        'candidate_scores': candidate_scores,
        'signals_used': signals_used,
        'skipped_signals': skipped_signals,
        'evidence': evidence,
    }


def build_top1_rerank_arm(baseline, matrix, score_features, *, fallback_fn):
    """Build the F_top1_rerank arm dict from A_baseline, C1 matrix, and PR-D score features."""
    try:
        res = rerank_top1_candidates(matrix, baseline['top3'], score_features)
    except (KeyError, TypeError, ValueError, OverflowError):
        return fallback_fn(baseline, 'INVALID_SCORE_MARKET_FEATURES', None)
    if not res['eligible']:
        return fallback_fn(baseline, res['reason'], res['evidence'])

    arm = deepcopy(baseline)
    arm['primary'] = res['primary']
    arm['top3'] = list(res['top3'])
    arm['matrix_basis'] = 'C1'
    arm['rerank_applied'] = res['rerank_applied']
    arm['changed_primary'] = res['changed_primary']
    arm['min_rerank_log_margin'] = MIN_RERANK_LOG_MARGIN
    arm['signal_weight'] = RERANK_SIGNAL_WEIGHT
    arm['signal_tilt_cap'] = SIGNAL_TILT_CAP
    arm['candidate_scores'] = res['candidate_scores']
    arm['signals_used'] = res['signals_used']
    arm['skipped_signals'] = res['skipped_signals']
    arm['evidence'] = res['evidence']
    return arm
