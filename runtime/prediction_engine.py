"""Single-model numerical prediction engine backed exclusively by WCPP-SHARP-KERNEL-1."""
import hashlib
import json
from pathlib import Path
import subprocess

try:
    from runtime.competition_scope import require
    from runtime.sharp_consensus_kernel import VERSION, predict
except ModuleNotFoundError:
    from competition_scope import require
    from sharp_consensus_kernel import VERSION, predict

ROOT = Path(__file__).resolve().parent
ENGINE_PATH = ROOT / 'sharp_consensus_kernel.py'


def file_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def object_sha256(value):
    raw = json.dumps(
        value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False,
    ).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def source_identity():
    """Attach the real checkout identity; never invent a version outside Git."""
    try:
        commit = subprocess.check_output(
            ['git', 'rev-parse', 'HEAD'], cwd=ROOT.parent,
            stderr=subprocess.DEVNULL, text=True, timeout=2,
        ).strip()
        dirty = bool(subprocess.check_output(
            ['git', 'status', '--porcelain'], cwd=ROOT.parent,
            stderr=subprocess.DEVNULL, timeout=2,
        ))
        return {'commit': commit, 'worktree_dirty': dirty, 'status': 'GIT_IDENTIFIED'}
    except (OSError, subprocess.SubprocessError):
        return {'commit': None, 'worktree_dirty': None, 'status': 'GIT_UNAVAILABLE'}


def predict_match(fixture):
    """Validate basic regulation-90 scope and run WCPP-SHARP-KERNEL-1."""
    require(fixture)
    prediction = predict(fixture)
    return {
        'engine': 'sharp_consensus_kernel.predict',
        'engine_path': ENGINE_PATH,
        'model_version': VERSION,
        'prediction': prediction,
    }
