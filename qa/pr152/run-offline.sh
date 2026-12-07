#!/bin/sh
set -eu
umask 077

if [ "$#" -ne 1 ]; then
    printf '%s\n' '用法：sh run-offline.sh 新结果目录' >&2
    exit 2
fi
if [ "$(uname -s)/$(uname -m)" != 'Linux/x86_64' ]; then
    printf '%s\n' '随包解释器要求 Linux x86_64。' >&2
    exit 2
fi
if ! command -v git >/dev/null; then
    printf '%s\n' '离线验证需要 Git。' >&2
    exit 2
fi

kit=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
result=$(realpath -m -- "$1")
package="$kit"
parent=$(dirname -- "$kit")
if [ "${kit##*/}" = kit ] && [ -f "$parent/artifact.json" ] && [ -f "$parent/SHA256SUMS" ]; then
    package="$parent"
fi
case "$result/" in
    "$package/"*) printf '%s\n' '请在离线包外建立结果目录。' >&2; exit 2 ;;
esac
if [ -e "$1" ] || [ -L "$1" ]; then
    printf '%s\n' '结果目录必须是新路径。' >&2
    exit 2
fi
(cd "$kit" && LC_ALL=C sha256sum --strict --quiet --check SHA256SUMS)

mkdir -p -- "$(dirname -- "$result")"
mkdir -- "$result"
runtime="$result/runtime"
mkdir -- "$runtime" "$runtime/tmp" "$runtime/home"
trap 'rm -rf -- "$runtime/tmp" "$runtime/home"' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

py="$runtime/python/bin/python3.12"
runtime_python() {
    env -i PATH="$runtime/python/bin:$PATH" HOME="$runtime/home" TMPDIR="$runtime/tmp" \
        LC_ALL=C.UTF-8 TZ=UTC PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1 \
        OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 NPY_DISABLE_CPU_FEATURES=AVX512F \
        PIP_CONFIG_FILE=/dev/null PIP_NO_INDEX=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
        GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ALLOW_PROTOCOL=file \
        GIT_TERMINAL_PROMPT=0 GIT_NO_LAZY_FETCH=1 GIT_NO_REPLACE_OBJECTS=1 \
        "$py" -I -B "$@"
}

vendor="$kit/vendor"
archive="$vendor/cpython-3.12.14+20260825-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
log="$result/runtime-install.log"
if ! (
    env -u TAR_OPTIONS -u GZIP tar -xzf "$archive" -C "$runtime" &&
    runtime_python --version &&
    runtime_python -m pip --isolated install --no-index --no-deps --require-hashes \
        --disable-pip-version-check --no-cache-dir --no-compile --root-user-action=ignore --only-binary=:all: \
        --find-links "$vendor" -r "$vendor/requirements-hashed.txt" &&
    runtime_python -c 'import numpy, scipy, scipy.linalg; print(f"NumPy {numpy.__version__}, SciPy {scipy.__version__}")'
) > "$log" 2>&1; then
    cat "$log" >&2
    printf '%s\n' '运行时还原失败。请检查结果目录允许执行程序，且系统提供 glibc 2.27 或更新版本。' >&2
    exit 1
fi

runtime_python "$kit/verify.py" run --out "$result"
