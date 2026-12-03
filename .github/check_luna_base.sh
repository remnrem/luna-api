#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CHECKOUT="${ROOT}/.luna-base-check"

REF="${LUNA_BASE_REF:-luna-1.9-dev}"

rm -rf "${CHECKOUT}"
git clone --branch "${REF}" https://github.com/remnrem/luna-base.git "${CHECKOUT}"

echo "luna-base remote: $(git -C "${CHECKOUT}" remote get-url origin)"
echo "luna-base ref: ${REF}"
echo "luna-base revision: $(git -C "${CHECKOUT}" rev-parse HEAD)"
git -C "${CHECKOUT}" log -1 --format='luna-base commit: %h %cI %s'

if ! git -C "${CHECKOUT}" grep -n write_db HEAD -- lunapi/lunapi.h lunapi/lunapi.cpp; then
  echo "ERROR: fetched luna-base does not contain write_db()" >&2
  exit 1
fi

# lunapi 1.9 native API: typed write_db/output formats and the result query bridge
for sym in write_db_format output_attach_format export_parquet; do
  git -C "${CHECKOUT}" grep -q "${sym}" HEAD -- lunapi/lunapi.h || { echo "ERROR: luna-base lacks ${sym}()" >&2; exit 1; }
done
git -C "${CHECKOUT}" cat-file -e HEAD:lunapi/result_query.h || { echo "ERROR: luna-base lacks lunapi/result_query.h" >&2; exit 1; }
git -C "${CHECKOUT}" cat-file -e HEAD:duckdb/malloc_arena.h || { echo "ERROR: luna-base lacks duckdb/malloc_arena.h" >&2; exit 1; }

echo "OK: fetched luna-base provides the lunapi 1.9 native API"
