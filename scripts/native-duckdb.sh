# shellcheck shell=bash
# Shared helpers for build-macos.sh / build-linux.sh (sourced, not executed).
#
# Pins luna-base, stages the static DuckDB SDK libluna links against, and
# writes the manifests cmake/LunapiNative.cmake validates:
#   depends/libluna-duckdb    0|1   (libluna built with DUCKDB=1)
#   depends/libluna-revision  sha   (exact luna-base commit)
#   depends/duckdb/           SDK   (include/, lib/libduckdb_static.a, lunapi-link.txt)
#
# Inputs (environment):
#   LUNA_BASE_REF     branch, tag or commit of remnrem/luna-base (default luna-1.9-dev)
#   LUNA_BASE_REPO    clone URL (default https://github.com/remnrem/luna-base.git)
#   LUNAPI_DUCKDB     1 (default) or 0 for an SQLite-only developer build
#   DUCKDB_JOBS       parallel jobs for the one-off DuckDB SDK build (default 4)
# Requires: CACHE_DIR, DEPS_DIR set by the caller.

LUNA_BASE_REF="${LUNA_BASE_REF:-luna-1.9-dev}"
LUNA_BASE_REPO="${LUNA_BASE_REPO:-https://github.com/remnrem/luna-base.git}"
LUNAPI_DUCKDB="${LUNAPI_DUCKDB:-1}"
case "${LUNAPI_DUCKDB}" in
  0|1) ;;
  *) echo "LUNAPI_DUCKDB must be 0 or 1" >&2; exit 2 ;;
esac
DUCKDB_CACHE="${CACHE_DIR}/duckdb"
DUCKDB_DIST="${DEPS_DIR}/duckdb"
# Must match luna-base scripts/ci/build_duckdb.py (checked against its manifest).
DUCKDB_VERSION="2.0.1"

# Resolve LUNA_BASE_REF to a full commit once, so every artifact of one build
# (and the cache check) refers to the same luna-base source.
resolve_luna_base_commit() {
  if [[ -n "${LUNA_BASE_COMMIT:-}" ]]; then
    return 0
  fi
  if [[ "${LUNA_BASE_REF}" =~ ^[0-9a-f]{40}$ ]]; then
    LUNA_BASE_COMMIT="${LUNA_BASE_REF}"
  else
    LUNA_BASE_COMMIT="$(git ls-remote "${LUNA_BASE_REPO}" "refs/heads/${LUNA_BASE_REF}" "refs/tags/${LUNA_BASE_REF}^{}" "refs/tags/${LUNA_BASE_REF}" | awk 'NR==1{print $1}')"
  fi
  if [[ ! "${LUNA_BASE_COMMIT}" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Could not resolve LUNA_BASE_REF='${LUNA_BASE_REF}' in ${LUNA_BASE_REPO}" >&2
    exit 1
  fi
  export LUNA_BASE_COMMIT
  echo "luna-base: ${LUNA_BASE_REF} -> ${LUNA_BASE_COMMIT}"
}

# Fresh checkout of the pinned commit into DEPS_DIR/luna-base.
checkout_luna_base() {
  resolve_luna_base_commit
  local dst="${DEPS_DIR}/luna-base"
  if [[ -L "${dst}" ]]; then
    echo "${dst} is a symlink (local development tree); refusing to replace it" >&2
    exit 1
  fi
  rm -rf "${dst}"
  git init -q "${dst}"
  git -C "${dst}" remote add origin "${LUNA_BASE_REPO}"
  git -C "${dst}" fetch -q --depth 1 origin "${LUNA_BASE_COMMIT}"
  git -C "${dst}" checkout -q --detach FETCH_HEAD
  local got
  got="$(git -C "${dst}" rev-parse HEAD)"
  if [[ "${got}" != "${LUNA_BASE_COMMIT}" ]]; then
    echo "luna-base checkout is ${got}, expected ${LUNA_BASE_COMMIT}" >&2
    exit 1
  fi
}

have_duckdb_cache() {
  [[ "${LUNAPI_DUCKDB}" == 0 ]] && return 0
  [[ -f "${DUCKDB_CACHE}/lib/libduckdb_static.a" \
     && -f "${DUCKDB_CACHE}/include/duckdb.h" \
     && -f "${DUCKDB_CACHE}/include/luna_duckdb_static.h" \
     && -f "${DUCKDB_CACHE}/manifest.json" ]] || return 1
  grep -q "\"version\": \"${DUCKDB_VERSION}\"" "${DUCKDB_CACHE}/manifest.json" || return 1
  case "${DUCKDB_OSX_ARCH:-$(uname -m)}" in
    x86_64|amd64)
      grep -q '"cpu_target": "x86-64"' "${DUCKDB_CACHE}/manifest.json" || return 1
      ;;
  esac
}

# Build the SDK with luna-base's pinned builder (needs CMake; done once and cached).
build_duckdb_sdk() {
  [[ "${LUNAPI_DUCKDB}" == 0 ]] && return 0
  have_duckdb_cache && return 0
  local src="${DEPS_DIR}/luna-base"
  [[ -f "${src}/scripts/ci/build_duckdb.py" ]] || { echo "luna-base checkout lacks scripts/ci/build_duckdb.py" >&2; exit 1; }
  command -v cmake >/dev/null || { echo "CMake is required to build the DuckDB SDK" >&2; exit 1; }
  local extra=()
  if [[ "$(uname -s)" == "Darwin" ]]; then
    extra+=(--osx-arch "${DUCKDB_OSX_ARCH:-$(uname -m)}")
  fi
  rm -rf "${DUCKDB_CACHE}"
  python3 "${src}/scripts/ci/build_duckdb.py" \
    --prefix "${DUCKDB_CACHE}" \
    --source "${DEPS_DIR}/duckdb-source" \
    --build-dir "${DEPS_DIR}/duckdb-build" \
    --generator "Unix Makefiles" --jobs "${DUCKDB_JOBS:-4}" --no-shared "${extra[@]}"
  have_duckdb_cache || { echo "DuckDB SDK build did not produce a complete SDK" >&2; exit 1; }
}

restore_duckdb() {
  rm -rf "${DUCKDB_DIST}"
  [[ "${LUNAPI_DUCKDB}" == 0 ]] && return 0
  cp -R "${DUCKDB_CACHE}" "${DUCKDB_DIST}"
}

# make arguments for libluna
luna_duckdb_make_args() {
  if [[ "${LUNAPI_DUCKDB}" == 1 ]]; then
    echo "DUCKDB=1 DUCKDB_PATH=${DUCKDB_CACHE}"
  else
    echo "DUCKDB=0"
  fi
}

write_luna_manifests() {
  local dir="$1"
  echo "${LUNAPI_DUCKDB}" > "${dir}/libluna-duckdb"
  echo "${LUNA_BASE_COMMIT}" > "${dir}/libluna-revision"
}

# A cached libluna is reusable only for the same luna-base commit and DuckDB setting.
luna_cache_matches() {
  resolve_luna_base_commit
  local cached_duck cached_rev
  cached_duck="$(cat "${CACHE_DIR}/libluna-duckdb" 2>/dev/null || echo 0)"   # pre-1.9 caches: no DuckDB
  cached_rev="$(cat "${CACHE_DIR}/libluna-revision" 2>/dev/null || echo unknown)"
  if [[ "${cached_duck}" != "${LUNAPI_DUCKDB}" ]]; then
    echo "Cached libluna DUCKDB=${cached_duck}; requested LUNAPI_DUCKDB=${LUNAPI_DUCKDB}. Rebuild with NATIVE_DEPS_MODE=luna." >&2
    return 1
  fi
  if [[ "${cached_rev}" != "${LUNA_BASE_COMMIT}" ]]; then
    echo "Cached libluna is luna-base ${cached_rev}; requested ${LUNA_BASE_COMMIT}. Rebuild with NATIVE_DEPS_MODE=luna." >&2
    return 1
  fi
  have_duckdb_cache || { echo "DuckDB SDK cache is missing or incomplete" >&2; return 1; }
}
