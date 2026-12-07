#!/bin/sh
set -eu
umask 077

if [ "$#" -ne 2 ]; then
    printf '%s\n' '用法  sh recheck.sh 原包已还原结果目录 新结果目录' >&2
    exit 2
fi

delta=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
original=$(CDPATH= cd -- "$1" && pwd -P)
out=$(realpath -m -- "$2")
case "$out/" in
    "$delta/"*|"$original/"*) printf '%s\n' '请将结果写在工件和原结果目录之外。' >&2; exit 2 ;;
esac

(cd "$delta" && sha256sum --strict --check SHA256SUMS)
previous=fae4ed37c2a6d1eb07059c8f983100b840827a8c
revision=$(cat "$delta/revision.txt")
tree=$(cat "$delta/tree.txt")
original_head="$original/repos/head"
python="$original/runtime/python/bin/python3.12"
export GIT_ALLOW_PROTOCOL=file GIT_NO_LAZY_FETCH=1 GIT_NO_REPLACE_OBJECTS=1
export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
test "$(git -C "$original_head" rev-parse HEAD)" = "$previous"
test -x "$python"

mkdir -- "$out"
source="$out/source"
git clone --quiet --no-local --no-tags --depth=1 "$original_head" "$source"
git -C "$source" bundle verify "$delta/source.bundle"
git -C "$source" fetch --quiet --no-tags "$delta/source.bundle" refs/heads/pr152-clock-recheck
test "$(git -C "$source" rev-parse FETCH_HEAD)" = "$revision"
test "$(git -C "$source" show -s --format=%P "$revision")" = "$previous"
test "$(git -C "$source" rev-parse "$revision^{tree}")" = "$tree"
git -C "$source" checkout --quiet --detach "$revision"
test "$(git -C "$source" cat-file commit HEAD | git -C "$source" hash-object -t commit --stdin)" = "$revision"
test -z "$(git -C "$source" status --porcelain=v1 --untracked-files=all)"
git -C "$source" fsck --full --strict --no-reflogs --no-dangling
printf '\n审核提交 %s\n根树 %s\n\n' "$revision" "$tree"

cd "$source"
PYTHONPATH="$source:$source/runtime" PYTHONNOUSERSITE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
    "$python" -B -m unittest -v \
    runtime.test_candidate_publication.CandidatePublicationTests.test_prediction_cli_checks_archive_and_direct_capture_clocks_before_first_freeze \
    runtime.research.test_candidate_feature_coverage
