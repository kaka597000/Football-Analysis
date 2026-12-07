#!/bin/sh
# Restore the pinned Linux runtime; the input kit stays read-only.
set -eu
if [ "$#" -lt 1 ]; then
    echo "用法：sh run-offline.sh 新建的结果目录" >&2
    exit 2
fi
kit=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
if [ "$(uname -s)/$(uname -m)" != "Linux/x86_64" ]; then
    echo "内置解释器适用于 Linux x86_64。已有锁定解释器可使用 run_qa.py run。" >&2
    exit 2
fi
command -v git >/dev/null
(cd "$kit" && sha256sum --quiet -c SHA256SUMS)
mkdir -p -- "$(dirname -- "$1")"
parent=$(CDPATH= cd -- "$(dirname -- "$1")" && pwd -P)
target="$parent/$(basename -- "$1")"
shift
case "$target/" in "$kit/"*) echo "结果目录必须在离线包外。" >&2; exit 2;; esac
runtime=$(mktemp -d)
trap 'rm -rf -- "$runtime"' EXIT HUP INT TERM
mkdir -- "$target" "$runtime/tmp"
export TMPDIR="$runtime/tmp" PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
unset PYTHONPATH PYTHONHOME PYTHONOPTIMIZE
export PIP_CONFIG_FILE=/dev/null PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ALLOW_PROTOCOL=file GIT_TERMINAL_PROMPT=0
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
tar -xzf "$kit/vendor/cpython-3.12.14+20260825-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz" -C "$runtime"
py="$runtime/python/bin/python3.12"
"$py" -I -B -m pip install --disable-pip-version-check --no-index --no-deps --no-cache-dir --no-compile --require-hashes \
    --find-links "$kit/vendor" -r "$kit/vendor/requirements-hashed.txt" > "$target/runtime-install.log" 2>&1 || {
    cat "$target/runtime-install.log" >&2
    exit 1
}
PATH="$runtime/python/bin:$PATH"
export PATH
"$py" -I -B "$kit/run_qa.py" run --out "$target" "$@"
