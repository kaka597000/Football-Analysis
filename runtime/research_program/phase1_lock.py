"""Content-bound research locks, shared by replay and the read-only prediction reference."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BEIJING = timezone(timedelta(hours=8))
VERSION = 'WCPP-PHASE1-CONTEXT-1'
MODEL_FILES = (
    'runtime/research_program/kpi_marginal_models.py',
    'runtime/research_program/kpi_feature_pipeline.py',
    'runtime/research_program/phase1_evaluation.py',
    'scripts/phase1_incremental.py',
    'runtime/research_program/kpi_score_kernel_v2.py',
    'runtime/research_program/kpi_selective_ranker.py',
    'runtime/research_program/phase1_lock.py',
    'runtime/research_program/sharp_consensus_kernel.py',
    'runtime/research_program/market_baseline.py',
    'runtime/research_program/kpi_sharp_replay.py',
    'runtime/research_program/kpi_stage1_scorecard.py',
    'runtime/research_program/kpi_validation.py',
    'runtime/research_program/kpi_possession_identity.py',
    'runtime/research_program/three_arm_model.py',
    'scripts/kpi_market_history_inputs.py',
    'scripts/phase1_context_inputs.py',
    'scripts/eval_phase1_kpi.py',
)
DEFAULT_LOCK = Path(__file__).with_name('phase1_context_lock.json')


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'),
                      allow_nan=False).encode('utf-8')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def current_sources():
    return {name: sha((ROOT / name).read_bytes()) for name in MODEL_FILES}


def now_beijing():
    return datetime.now(BEIJING).isoformat()


def verify_lock(document):
    if document.get('version') != VERSION or document.get('protocol') != 'WCPP-KPI-REGISTRATION-1':
        raise ValueError('unknown phase-one registration or research lock')
    payload = dict(document)
    signature = payload.pop('sha256', None)
    if signature != sha(encode(payload)) or document['sources'] != current_sources():
        raise ValueError('research parameters or registered source fingerprint changed')
    return document


def load_lock(path=DEFAULT_LOCK):
    return verify_lock(json.loads(Path(path).read_bytes()))
