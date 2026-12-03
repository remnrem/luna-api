#    --------------------------------------------------------------------
#
#    This file is part of Luna.
#
#    LUNA is free software: you can redistribute it and/or modify
#    it under the terms of the GNU General Public License as published by
#    the Free Software Foundation, either version 3 of the License, or
#    (at your option) any later version.
#
#    Luna is distributed in the hope that it will be useful,
#    but WITHOUT ANY WARRANTY; without even the implied warranty of
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#    GNU General Public License for more details.
#
#    You should have received a copy of the GNU General Public License
#    along with Luna. If not, see <http://www.gnu.org/licenses/>.
#
#    Please see LICENSE.txt for more details.
#
#    --------------------------------------------------------------------

"""Result-database formats, capabilities and typed table conversion.

This module is the single place that decides which result-database format a
persisted write uses, and how native result tables become pandas objects.

Formats
-------
``"duckdb"``
    Typed DuckDB result database (Luna typed-results schema). This is the
    default for new persisted output from the Python API in lunapi 1.9.
``"sqlite"``
    The original Luna SQLite (destrat) database. Always available, and fully
    supported: request it explicitly with ``format="sqlite"``.

The format of a database being *read* is always detected from the file
header, never from its name or from the current output default, so existing
SQLite files remain readable. Both formats may use any suffix; ``.db`` is
the convention for either.

Ordinary in-memory evaluation (``proj.proc()``, ``inst.proc()``) never
creates a database file; these defaults only concern persisted results.
"""

from __future__ import annotations

import math
import os

import pandas as pd

import lunapi.lunapi0 as _luna


DEFAULT_FORMAT = "duckdb"
FORMATS = ("sqlite", "duckdb")


class ResultFormatError(ValueError):
    """An unknown result-database format was requested."""


class FormatUnavailableError(RuntimeError):
    """The requested result-database format is not compiled into this build."""


def has_duckdb() -> bool:
    """Return ``True`` if this build supports DuckDB result databases and Parquet."""
    return bool(_luna.has_duckdb())


def capabilities() -> dict:
    """Return a compact report of result I/O support in this build.

    Returns
    -------
    dict
        ``duckdb`` (bool), ``duckdb_version`` (str), ``parquet`` (bool),
        ``read_formats`` / ``write_formats`` (tuples), ``default_format``,
        ``luna_version`` and ``luna_base_revision`` (the paired native
        libluna revision recorded at build time, if known).
    """
    duck = has_duckdb()
    formats = FORMATS if duck else ("sqlite",)
    return {
        "duckdb": duck,
        "duckdb_version": _luna.duckdb_version() if duck else "",
        "parquet": duck,
        "read_formats": tuple(f for f in FORMATS if _luna.result_can_read(f)),
        "write_formats": formats,
        "default_format": DEFAULT_FORMAT,
        "luna_version": _luna.version(),
        "luna_base_revision": getattr(_luna, "luna_base_revision", ""),
    }


def resolve_format(format=None) -> str:
    """Validate a requested output format; ``None`` selects :data:`DEFAULT_FORMAT`.

    Raises
    ------
    ResultFormatError
        For anything other than ``"sqlite"`` or ``"duckdb"``.
    FormatUnavailableError
        For ``"duckdb"`` in a build without DuckDB support. There is no
        silent fallback to SQLite; pass ``format="sqlite"`` explicitly.
    """
    fmt = DEFAULT_FORMAT if format is None else format
    if not isinstance(fmt, str) or fmt.lower() not in FORMATS:
        raise ResultFormatError(
            f"result format must be 'sqlite' or 'duckdb', not {format!r}"
        )
    fmt = fmt.lower()
    if fmt == "duckdb" and not has_duckdb():
        raise FormatUnavailableError(
            "this lunapi build has no DuckDB support; DuckDB is the default "
            "result format in lunapi 1.9. Pass format='sqlite' explicitly, "
            "or install an official wheel built with DuckDB."
        )
    return fmt


def detect_format(path) -> str:
    """Return ``'sqlite'``, ``'duckdb'``, ``'absent'`` or ``'unknown'`` from the file header."""
    return _luna.result_format(normalize_path(path))


def normalize_path(path) -> str:
    """``os.fspath`` plus ``~`` expansion; rejects non-path values."""
    if path is None:
        raise TypeError("a file path is required")
    return os.path.expanduser(os.fspath(path))


def output_path(path) -> str:
    """Normalize and validate a result *output* path before anything is touched."""
    p = normalize_path(path)
    if p in ("", "-", ":memory:") or os.path.isdir(p):
        raise ValueError(f"result output requires a file path, not {path!r}")
    return p


def existing_input(path) -> str:
    """Normalize an input database path and require that it exists.

    Native imports return an empty ID list for a missing path without
    replacing the previous result cache; rejecting the path here avoids
    presenting stale cached results as newly imported data.
    """
    p = normalize_path(path)
    if not os.path.isfile(p):
        raise FileNotFoundError(f"result database not found: {p}")
    fmt = detect_format(p)
    if fmt not in FORMATS:
        raise ValueError(f"{p} is neither an SQLite nor a DuckDB Luna results database")
    if not _luna.result_can_read(fmt):
        raise FormatUnavailableError(f"{p} is a DuckDB database; this build has no DuckDB support")
    return p


def normalize_ids(ids, split=False):
    """Normalize an ID selection.

    ``None`` means all IDs. A single string is one ID (or, with
    ``split=True``, whitespace-separated IDs, for APIs that historically
    promised that). Any other iterable is a collection of IDs; an empty one
    explicitly selects nobody.
    """
    if ids is None:
        return None
    if isinstance(ids, (str, os.PathLike)):
        ids = os.fspath(ids)
        return ids.split() if split else [ids]
    out = []
    for x in ids:
        if not isinstance(x, str):
            raise TypeError(f"IDs must be strings, not {type(x).__name__}")
        out.append(x)
    return out


# ---------------------------------------------------------------------------
# Exact-table Parquet export (file -> file; no project state involved)
# ---------------------------------------------------------------------------

# An ID that cannot occur in a sample list: native result APIs treat an empty
# ID set as "everyone", so an explicitly empty selection is sent as this.
NO_IDS = "\x1f<lunapi: no individuals>\x1f"


def table_key(strata) -> str:
    """Native table key for logical factor names (``'CH_F'``, ``['F', 'CH']``, ``'BL'``).

    Factors are sorted; interval tables (``T``) are keyed by their ``T1``/``T2``
    endpoint fields, as listed by ``proj.strata()``.
    """
    if isinstance(strata, (list, tuple, set)):
        parts = [str(x) for x in strata]
    else:
        parts = [] if strata in (None, "", ".", "BL") else str(strata).split("_")
    if "T" in parts:
        parts = [x for x in parts if x != "T"] + ["T1", "T2"]
    return "_".join(sorted(set(parts))) or "BL"


def export_table(database, output, command, strata="BL", variables=None, ids=None, sort=False) -> str:
    """Export one stored command/strata table from a result database to Parquet.

    See :meth:`lunapi.destrat.destrat.export_table`. Returns the output path.
    """
    db = existing_input(database)
    out = output_path(output)
    variables = normalize_ids(variables)
    if variables is not None and not variables:
        raise ValueError("no variables selected for Parquet export")
    ids = normalize_ids(ids)
    if ids is not None and not ids:
        ids = [NO_IDS]
    # The native exporter is a member of the engine singleton but uses none
    # of its state (sample list, variables, result cache, output).
    _luna.inaugurate().export_parquet(
        db, out, str(command).lstrip("+#"), table_key(strata),
        set(variables) if variables is not None else None,
        set(ids) if ids is not None else None, bool(sort))
    return out


# ---------------------------------------------------------------------------
# Typed native columns -> pandas
# ---------------------------------------------------------------------------

def _typed_series(kind, values, missing, levels):
    import numpy as np
    if kind == "i":
        if missing is None:
            return pd.Series(values, dtype="int64", copy=False)
        return pd.Series(pd.arrays.IntegerArray(values, missing), copy=False)
    if kind == "f":
        return pd.Series(values, dtype="float64", copy=False)
    if kind == "b":
        if missing is None:
            return pd.Series(values, dtype="bool", copy=False)
        return pd.Series(pd.arrays.BooleanArray(values, missing), copy=False)
    if kind == "s":
        # one Python string per distinct value, shared by every row holding it
        lv = np.empty(len(levels) + 1, dtype=object)
        lv[:-1] = levels
        lv[-1] = None   # code -1 (missing)
        return pd.Series(lv[values], dtype="object", copy=False)
    return pd.Series(values, dtype="object")


def columns_to_frame(columns) -> pd.DataFrame:
    """DataFrame from native typed columns ``[(name, kind, values, missing, levels)]``.

    Numeric and boolean columns arrive as NumPy arrays (no per-value Python
    objects); text arrives dictionary-encoded. Dtypes follow
    :func:`column_series`: ``int64``/``Int64``, ``float64``,
    ``bool``/``boolean``, and ``object`` for text or mixed values.
    """
    columns = list(columns)
    if not columns:
        return pd.DataFrame()
    names = [c[0] for c in columns]
    series = {i: _typed_series(*c[1:]) for i, c in enumerate(columns)}
    frame = pd.DataFrame(series, copy=False)
    frame.columns = names
    return frame


# ---------------------------------------------------------------------------
# Lazily imported result databases, and the size guard
# ---------------------------------------------------------------------------

#: Largest table, in values (rows x columns), that is loaded into memory
#: without ``force=True``. About 8-10 bytes per value once loaded. ``None``
#: disables the check.
LOAD_LIMIT = 100_000_000


class ResultSizeError(RuntimeError):
    """A load would exceed :data:`LOAD_LIMIT` values; nothing was loaded."""


class ResultChangedError(RuntimeError):
    """An imported result database changed on disk after it was imported."""


def _count(n):
    for unit, div in (("billion", 1e9), ("million", 1e6), ("thousand", 1e3)):
        if n >= div:
            return f"{n / div:.1f} {unit}"
    return str(int(n))


def check_load(what, rows, values, force=False, hint=""):
    """Raise :class:`ResultSizeError` if *values* exceeds :data:`LOAD_LIMIT` (unless *force*)."""
    if force or LOAD_LIMIT is None or values <= LOAD_LIMIT:
        return
    gb = values * 9 / 1e9
    raise ResultSizeError(
        f"{what}: about {_count(rows)} rows, {_count(values)} values "
        f"(roughly {gb:.1f} GB in memory), over the load limit of "
        f"{_count(LOAD_LIMIT)} values. Nothing was loaded. Options: select "
        f"individuals (import_db(path, ids)); stream the table to Parquet "
        f"with lp.destrat(path).export_table(...); query a subset with "
        f"lp.destrat(path).get(...){hint}; or pass force=True "
        f"(lunapi.resultdb.LOAD_LIMIT sets the limit)."
    )


class StoredResults:
    """A result database opened for lazy table access (``proj.import_db``).

    Opening reads only the catalog: which command/strata tables exist and
    their sizes. Each :meth:`table` call reads that one table from the file
    (opened read-only for the call, so the file is never held open or
    locked). The file must not change while it is in use: a changed size or
    modification time raises :class:`ResultChangedError`.
    """

    def __init__(self, path, ids=None):
        self.path = existing_input(path)
        sel = normalize_ids(ids)
        self.selected = None if sel is None else list(sel)
        self._stamp = self._stat()
        if sel is not None and not sel:
            cat = {"format": detect_format(self.path), "ids": [], "tables": []}
        else:
            cat = _luna.result_tables(self.path, None if sel is None else set(sel))
        self.format = cat["format"]
        self.ids = list(cat["ids"])
        self._tables = {}
        for cmd, strata, factors, variables, rows, values in cat["tables"]:
            self._tables[(cmd, strata)] = {
                "command": cmd, "strata": strata, "factors": list(factors),
                "variables": list(variables), "rows": int(rows), "values": int(values),
            }

    def _stat(self):
        st = os.stat(self.path)
        return (st.st_size, st.st_mtime_ns)

    def check(self):
        """Raise :class:`ResultChangedError` if the file changed since it was opened."""
        try:
            now = self._stat()
        except FileNotFoundError:
            now = None
        if now != self._stamp:
            raise ResultChangedError(
                f"{self.path} changed after it was imported; import it again"
            )

    def pairs(self):
        """Sorted ``(command, strata)`` pairs, as ``proj.strata()`` lists them."""
        return sorted(self._tables)

    def commands(self):
        return sorted({c for c, _ in self._tables})

    def info(self, cmd, strata):
        """Catalog entry (factors, variables, rows, values) or ``None``."""
        return self._tables.get((cmd, strata))

    def columns(self, cmd, strata):
        t = self._tables.get((cmd, strata))
        if t is None:
            return []
        return ["ID"] + t["factors"] + t["variables"]

    def cells(self, t):
        """Values a loaded table holds: rows x (ID + factors + variables)."""
        return t["rows"] * (1 + len(t["factors"]) + len(t["variables"]))

    def total_cells(self):
        return sum(self.cells(t) for t in self._tables.values())

    def table(self, cmd, strata, force=False, sort=False) -> pd.DataFrame:
        """Load one table.

        Rows are as stored (typed DuckDB: individuals in the order they were
        written, then write order; SQLite: the eager import's order), or,
        with ``sort=True``, ordered by ID and then the factor columns.
        """
        t = self._tables.get((cmd, strata))
        if t is None:
            return pd.DataFrame()
        check_load(f"{cmd} {strata}", t["rows"], self.cells(t), force,
                   hint=", which also applies level filters")
        self.check()
        cols = _luna.result_table(self.path, cmd, strata,
                                  None if self.selected is None else set(self.selected), bool(sort))
        self.check()
        return columns_to_frame(cols)


# ---------------------------------------------------------------------------
# Native tables -> pandas
# ---------------------------------------------------------------------------

_INT64_MIN, _INT64_MAX = -(2 ** 63), 2 ** 63 - 1


def _is_missing(v):
    return v is None or (isinstance(v, float) and math.isnan(v))


def column_series(values, name=None, type_hint=None) -> pd.Series:
    """Build one Series from native values without cross-column coercion.

    - booleans (with missing) -> ``bool`` / nullable ``boolean``
    - integers (with missing) -> ``int64`` / nullable ``Int64`` (never float)
    - reals, or reals mixed with integers -> ``float64``
    - text -> ``object`` with ``None`` for missing; text is never parsed
    - mixed text and numbers -> ``object`` with values as returned
    - all-missing columns use *type_hint* (a native logical type) when known
    """
    values = list(values)
    kinds = set()
    for v in values:
        if _is_missing(v):
            continue
        if isinstance(v, bool):
            kinds.add("b")
        elif isinstance(v, int):
            kinds.add("i")
        elif isinstance(v, float):
            kinds.add("f")
        else:
            kinds.add("o")
        if "o" in kinds:
            break
    has_missing = any(_is_missing(v) for v in values)

    if not kinds:
        hint = (type_hint or "").upper()
        if hint == "BOOLEAN":
            return pd.Series([pd.NA] * len(values), dtype="boolean", name=name)
        if hint == "BIGINT":
            return pd.Series([pd.NA] * len(values), dtype="Int64", name=name)
        if hint == "DOUBLE":
            return pd.Series([math.nan] * len(values), dtype="float64", name=name)
        return pd.Series([None] * len(values), dtype="object", name=name)
    if kinds == {"b"}:
        if has_missing:
            return pd.Series([pd.NA if _is_missing(v) else v for v in values], dtype="boolean", name=name)
        return pd.Series(values, dtype="bool", name=name)
    if kinds == {"i"}:
        if all(_INT64_MIN <= v <= _INT64_MAX for v in values if not _is_missing(v)):
            if has_missing:
                return pd.Series([pd.NA if _is_missing(v) else v for v in values], dtype="Int64", name=name)
            return pd.Series(values, dtype="int64", name=name)
        return pd.Series(values, dtype="object", name=name)
    if kinds <= {"i", "f"}:
        # Native promotion already rejects integers that a double cannot hold.
        return pd.Series([math.nan if _is_missing(v) else float(v) for v in values], dtype="float64", name=name)
    return pd.Series([None if _is_missing(v) else v for v in values], dtype="object", name=name)


def frame_from_columns(columns, data, types=None) -> pd.DataFrame:
    """Build a DataFrame column by column from column-major native data.

    Avoids ``pd.DataFrame(data).T``, which forms one homogeneous matrix and can
    coerce large integers to float or every column to ``object``. Column
    names and order are preserved exactly.
    """
    columns = list(columns)
    data = list(data)
    if len(columns) != len(data):
        raise ValueError(f"{len(columns)} column names for {len(data)} data columns")
    if types is None:
        types = [None] * len(columns)
    series = [column_series(col, None, t) for col, t in zip(data, types)]
    nrows = len(series[0]) if series else 0
    frame = pd.DataFrame({i: s for i, s in enumerate(series)}, index=pd.RangeIndex(nrows))
    frame.columns = columns
    return frame


def table_to_frame(table) -> pd.DataFrame:
    """Convert one native ``(columns, data)`` result tuple to a DataFrame."""
    return frame_from_columns(table[0], table[1])


# ---------------------------------------------------------------------------
# pandas / ProcResult -> native write_db() input
# ---------------------------------------------------------------------------

def _column_values(series):
    """Python scalars for one DataFrame column; missing values become ``None``."""
    out = []
    for v in series.tolist():
        if v is None or v is pd.NA or v is pd.NaT:
            out.append(None)
        elif isinstance(v, float) and math.isnan(v):
            out.append(None)
        else:
            out.append(v)
    return out


def frame_to_native(df):
    """``(columns, column-major values)`` for a DataFrame, preserving dtypes."""
    if not isinstance(df, pd.DataFrame):
        raise TypeError(f"expected a pandas DataFrame, not {type(df).__name__}")
    cols = [str(c) for c in df.columns]
    if len(set(cols)) != len(cols):
        raise ValueError("result table has duplicate column names")
    return cols, [_column_values(df.iloc[:, j]) for j in range(df.shape[1])]


def _split_key(key):
    if isinstance(key, tuple) and len(key) == 2:
        return str(key[0]), str(key[1])
    if isinstance(key, str) and ": " in key:
        cmd, strata = key.split(": ", 1)
        return cmd, strata
    if isinstance(key, str):
        return key, "BL"
    raise TypeError(f"unrecognized table key {key!r}; use 'CMD: STRATA' or (cmd, strata)")


def tables_to_native(tables):
    """Normalize result tables for native ``write_db``.

    Accepts the native nested form ``{cmd: {strata: (columns, data)}}``, a
    mapping of ``'CMD: STRATA'`` / ``(cmd, strata)`` keys to DataFrames, or a
    :class:`~lunapi.parallel.ProcResult` with in-memory tables.
    """
    if hasattr(tables, "items") and not isinstance(tables, dict):
        tables = dict(tables.items())
    if not isinstance(tables, dict):
        raise TypeError("tables must be a dict or a ProcResult")
    native = {}
    for key, value in tables.items():
        if isinstance(value, dict):  # already nested native form
            for strata, spec in value.items():
                if isinstance(spec, pd.DataFrame):
                    spec = frame_to_native(spec)
                native.setdefault(str(key), {})[str(strata)] = tuple(spec)
            continue
        cmd, strata = _split_key(key)
        if isinstance(value, pd.DataFrame):
            value = frame_to_native(value)
        native.setdefault(cmd, {})[strata] = tuple(value)
    return native


__all__ = [
    "DEFAULT_FORMAT",
    "FORMATS",
    "FormatUnavailableError",
    "LOAD_LIMIT",
    "ResultChangedError",
    "ResultFormatError",
    "ResultSizeError",
    "StoredResults",
    "capabilities",
    "check_load",
    "columns_to_frame",
    "detect_format",
    "export_table",
    "has_duckdb",
    "resolve_format",
]
