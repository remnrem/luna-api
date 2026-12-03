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

"""Reader for Luna result databases (SQLite or typed DuckDB).

:class:`destrat` provides the query functionality of the ``destrat``
command-line tool without a subprocess. One or more databases (glob patterns
accepted, and SQLite and DuckDB files may be mixed) are opened read-only and
queried through Luna's native reader adapters: projections and subject /
variable / stratum filters are applied by the native backend, and only the
requested logical table is returned. Each file's format is detected from its
header, never from its name.

Example usage::

    import lunapi as lp

    db = lp.destrat('out/run-*.db')
    db.tables()                                   # summary of available data
    df = db.get('+PSD', r=['B', 'CH'])            # all PSD vars, all levels
    df = db.get('+PSD', r='B/ALPHA,SIGMA CH', v=['PSD'])  # destrat-style
    df = db.get('+PSD', r={'B': ['ALPHA','SIGMA'], 'CH': None}, v=['PSD'])
    df = db.get('STATS', r='E CH')                # epoch-level rows
    db.to_parquet('psd.parquet', '+PSD', r='CH F', v='PSD')

Semantics
---------
* The requested factor set (``r`` plus ``c``, including ``E``/``T``) must
  match one command table exactly, as in native destrat. Inputs without such
  a table are skipped; if none match, a warning is issued and an empty
  DataFrame returned.
* Values from several inputs are merged; for a repeated cell the later
  emission wins (repeated writes are undefined usage: use tags instead).
* Missing and not-written values are the same: they are ``NA``. Text values
  (including ``"NA"`` or dates) are returned verbatim, never guessed.
* Columns keep native types: integers are ``int64`` (``Int64`` when some are
  missing), reals ``float64``, booleans ``bool``/``boolean`` and text
  ``object``. SQLite stores whole-valued reals as integers and has no
  boolean type, so the same query can yield ``int64`` from SQLite where a
  typed DuckDB file yields ``float64``/``bool``.
* ``T`` interval rows are labelled ``START_STOP`` in native time-points.
"""

from __future__ import annotations

import glob
import os
import warnings
from collections import OrderedDict

import pandas as pd

import lunapi.lunapi0 as _luna

from .resultdb import (
    FormatUnavailableError,
    column_series,
    detect_format,
    normalize_ids,
    normalize_path,
    output_path,
)


# ---------------------------------------------------------------------------
# Selection helpers
# ---------------------------------------------------------------------------

def _parse_r(r):
    """Return an ordered ``{factor_name: set_of_levels_or_None}``.

    Accepted forms:
      - None                        -> {} (no factors)
      - list  ['B', 'CH']           -> all levels of each factor
      - dict  {'B': ['A','S'], 'CH': None}
      - str   'B/ALPHA,SIGMA CH'    -> destrat-style
    """
    if r is None:
        return OrderedDict()
    if isinstance(r, dict):
        out = OrderedDict()
        for k, v in r.items():
            if v is None:
                out[str(k)] = None
            elif isinstance(v, str):
                out[str(k)] = {v}
            else:
                out[str(k)] = {str(x) for x in v}
        return out
    if isinstance(r, str):
        r = r.split()
    result = OrderedDict()
    for token in r:
        parts = str(token).split('/', 1)
        fac = parts[0]
        if not fac:
            raise ValueError(f"invalid factor specification: {token!r}")
        if fac in result:
            raise ValueError(f"factor {fac!r} given more than once")
        result[fac] = set(parts[1].split(',')) if len(parts) > 1 else None
    return result


def _command_name(cmd):
    if cmd is None:
        return ""
    name = str(cmd).strip()
    if name.startswith('[') and name.endswith(']'):
        name = name[1:-1]
    return name.lstrip('+#')


def _resolve_files(pattern):
    items = pattern if isinstance(pattern, (list, tuple)) else [pattern]
    files = []
    for p in items:
        p = normalize_path(p)
        # an existing path is used as given (it may contain glob characters)
        matches = [p] if os.path.isfile(p) else sorted(glob.glob(p))
        for f in matches:
            if os.path.isfile(f) and f not in files:
                files.append(f)
    return files


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------

class destrat:
    """Read one or more Luna result databases (SQLite and/or DuckDB).

    Parameters
    ----------
    pattern : str, path-like, or list of these
        Glob pattern(s) or path(s) of Luna result databases.

    Examples
    --------
    >>> db = lp.destrat('out/run-*.db')
    >>> db.tables()
    >>> db.get('+PSD', r=['B', 'CH'], v=['PSD'])
    >>> db.get('+PSD', r='B/ALPHA,SIGMA CH', v=['PSD'])
    >>> db.get('+PSD', r={'B': ['ALPHA','SIGMA'], 'CH': None})
    >>> db.get('STATS', r='CH')

    Notes
    -----
    A reader is independent of the computation engine: queries never touch
    the project's result store or attached output. Close a database that is
    being written (``proj.output_close()``) before reading it.
    """

    def __init__(self, pattern, verbose=None):
        files = _resolve_files(pattern)
        if not files:
            raise FileNotFoundError(f"No result databases found matching: {pattern!r}")
        formats = {}
        for f in files:
            fmt = detect_format(f)
            if fmt not in ("sqlite", "duckdb"):
                raise ValueError(f"{f} is neither an SQLite nor a DuckDB Luna results database")
            if not _luna.result_can_read(fmt):
                raise FormatUnavailableError(f"{f} is a DuckDB database; this build has no DuckDB support")
            formats[f] = fmt
        self._files = files
        self._formats = formats
        self._info = {}
        if verbose or (verbose is None and len(files) > 1):
            print(f"attaching {len(files)} databases")

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------

    def _inspect(self, f, tables=True):
        info = self._info.get(f)
        if info is None or (tables and info.get("_tables") is not True):
            info = dict(_luna.result_inspect(f, tables))
            info["_tables"] = tables
            self._info[f] = info
        return info

    @property
    def files(self):
        """List of resolved database paths."""
        return list(self._files)

    @property
    def formats(self):
        """``{path: 'sqlite' | 'duckdb'}``, detected from file headers."""
        return dict(self._formats)

    def ids(self):
        """Individual IDs across all databases (first-seen order)."""
        seen = OrderedDict()
        for f in self._files:
            for i in self._inspect(f, tables=False)["ids"]:
                seen.setdefault(i, None)
        return list(seen)

    def commands(self):
        """Command names across all databases (first-seen order)."""
        seen = OrderedDict()
        for f in self._files:
            for c in self._inspect(f, tables=False)["commands"]:
                seen.setdefault(c, None)
        return list(seen)

    def tables(self):
        """Summary of command/factor tables and their variables, across all databases.

        Returns
        -------
        pandas.DataFrame
            Columns: ``CMD``, ``FACTORS`` (comma-separated, sorted; ``E``/``T``
            included where present), ``N_VARS``, ``VARIABLES``. Baseline values
            without a command are listed with ``CMD == 'NA'``.
        """
        groups = OrderedDict()
        for f in self._files:
            for t in self._inspect(f)["tables"]:
                key = (t["command"] or "NA", ",".join(t["factors"]))
                groups.setdefault(key, set()).update(t["variables"])
        rows = [
            {"CMD": cmd, "FACTORS": facs, "N_VARS": len(v), "VARIABLES": ",".join(sorted(v))}
            for (cmd, facs), v in groups.items()
        ]
        if not rows:
            return pd.DataFrame(columns=["CMD", "FACTORS", "N_VARS", "VARIABLES"])
        return pd.DataFrame(rows).sort_values(["CMD", "FACTORS"]).reset_index(drop=True)

    def vars(self, cmd=None):
        """List variables (``CMD``, ``VAR``), optionally for one command."""
        d = self.dictionary(cmd)
        if d.empty:
            return pd.DataFrame(columns=["CMD", "VAR"])
        return d[["CMD", "VAR"]].drop_duplicates().sort_values(["CMD", "VAR"]).reset_index(drop=True)

    def dictionary(self, cmd=None):
        """Variable dictionary: ``FILE``, ``CMD``, ``VAR``, ``LABEL``."""
        name = _command_name(cmd) if cmd is not None else None
        rows = []
        for f in self._files:
            for v in self._inspect(f, tables=False)["variables"]:
                if name is not None and v["command"] != name:
                    continue
                rows.append({"FILE": f, "CMD": v["command"], "VAR": v["variable"], "LABEL": v["label"]})
        return pd.DataFrame(rows, columns=["FILE", "CMD", "VAR", "LABEL"])

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def _request(self, cmd, r, v, ids, c):
        rows = _parse_r(r)
        cols = _parse_r(c)
        overlap = set(rows) & set(cols)
        if overlap:
            raise ValueError(f"factor(s) cannot appear in both r= and c=: {sorted(overlap)}")
        levels = {k: sorted(x) for k, x in list(rows.items()) + list(cols.items()) if x is not None}
        # v / ids: a single string is space-separated, as this API has always
        # documented; None selects all; an empty list selects none.
        return dict(
            command=_command_name(cmd),
            rows=list(rows),
            cols=list(cols),
            levels=levels,
            variables=normalize_ids(v, split=True),
            ids=normalize_ids(ids, split=True),
        )

    def get(self, cmd, r=None, v=None, ids=None, c=None):
        """Extract one logical table as a DataFrame.

        Parameters
        ----------
        cmd : str or None
            Command name; ``'+PSD'``, ``'#PSD'``, ``'[PSD]'`` and ``'PSD'`` are
            equivalent. ``None`` selects baseline values without a command.
        r : str, list, or dict, optional
            Row stratifiers; each level combination becomes a row:
            ``'B CH'``, ``['B', 'CH']``, ``'B/ALPHA,SIGMA CH'`` or
            ``{'B': ['ALPHA', 'SIGMA'], 'CH': None}``. Include ``'E'`` for
            epochs or ``'T'`` for intervals (levels ``START_STOP``).
        c : str, list, or dict, optional
            Column stratifiers, pivoted into ``VAR.FAC_LEVEL`` columns.
        v : str or list of str, optional
            Variables (space-separated string accepted). ``None``: all.
        ids : str or list of str, optional
            Individual IDs (space-separated string accepted). ``None``: all.

        Returns
        -------
        pandas.DataFrame
            ``ID``, row-factor columns, then variable columns (in *v* order,
            otherwise sorted; pivoted labels sorted within each variable).
            Rows are grouped by ID (sorted) in emission order.
        """
        req = self._request(cmd, r, v, ids, c)
        columns, types, data, matched = _luna.result_query(self._files, **req)
        if not matched:
            if req["variables"] == [] or req["ids"] == []:
                return pd.DataFrame(columns=columns)
            warnings.warn(f"No matching strata found for cmd={cmd!r}, r={r!r}, c={c!r}", stacklevel=2)
            return pd.DataFrame()
        nrows = len(data[0]) if data else 0
        if nrows == 0:
            return pd.DataFrame(columns=columns)
        frame = pd.DataFrame(
            {i: column_series(col, None, t) for i, (col, t) in enumerate(zip(data, types))},
            index=pd.RangeIndex(nrows),
        )
        frame.columns = columns
        return frame

    def to_parquet(self, path, cmd, r=None, v=None, ids=None, c=None):
        """Write the :meth:`get` selection to a typed Parquet file natively.

        Uses the same selection model as :meth:`get` (row/column factors,
        level restrictions, variables, IDs, multiple and mixed-format inputs)
        without building a DataFrame. Column types follow the extracted
        values; values are written at full precision (no display rounding).

        Notes
        -----
        The selection is materialized in native memory before writing (it
        is merged and pivoted), but never imported into the project result
        store or converted to pandas. For a single exact table from a large
        typed DuckDB file, :meth:`export_table` streams directly with
        declared column types. A Parquet file is an extracted table, not a
        Luna database: it cannot be re-imported with ``import_db``.
        Requires a build with DuckDB support.
        """
        out = output_path(path)
        req = self._request(cmd, r, v, ids, c)
        if req["variables"] == []:
            raise ValueError("no variables selected for Parquet export")
        _luna.result_export_parquet(self._files, out, **req)
        return out

    export_parquet = to_parquet

    def export_table(self, path, cmd, strata="BL", v=None, ids=None, sort=False):
        """Write one stored command/strata table, exactly as stored, to Parquet.

        Unlike :meth:`to_parquet` there are no pivots, level filters or
        merging: *strata* names the stored table's factors (``'CH_F'``,
        ``['CH', 'F']`` in any order, ``'BL'`` for baseline, ``T`` for
        intervals, which are written as ``T1``/``T2`` time-points). Output
        columns are ``ID``, the sorted factors, then the sorted variables.
        Unless *v* names them, variables with no values in the selected rows
        are left out, as in :meth:`lunapi.project.proj.table` (if none has
        values, all are kept, giving a typed empty file).

        Rows are written in stored order (as for ``proj.table()``); ``sort=True``
        orders them by ``ID`` then the factors, which for a DuckDB input costs
        time and memory for a sorted copy.

        For a typed DuckDB input the table is streamed by DuckDB with its
        declared column types, with nothing materialized in memory, so this is
        the fast path for very large (e.g. epoch-level) tables. SQLite inputs
        are materialized natively and typed from the written values.

        Parameters
        ----------
        path : str or path-like
          Parquet file to write; must differ from the input database.
        cmd : str
          Command, e.g. ``'PSD'`` (a leading ``+``/``#`` is ignored).
        strata : str or list of str
          Factors of the stored table.
        v, ids : str or list of str, optional
          Variables / individuals, as in :meth:`get` (a string may list
          several, space-separated); ``None`` selects all. An empty ``ids``
          list writes a typed empty table.
        sort : bool, default False
          Order rows by ``ID`` then the factors.

        Returns
        -------
        str
          The output path.

        Raises
        ------
        ValueError
          If this reader has more than one input (export each file's reader
          separately, or use :meth:`to_parquet` to merge), or no stored
          table matches.
        """
        if len(self._files) != 1:
            raise ValueError(
                f"export_table() needs a single input database, not {len(self._files)}; "
                "use destrat(f).export_table(...) per file, or to_parquet() to merge"
            )
        from .resultdb import export_table
        return export_table(self._files[0], path, _command_name(cmd), strata,
                            normalize_ids(v, split=True), normalize_ids(ids, split=True), sort)

    # ------------------------------------------------------------------
    # Repr
    # ------------------------------------------------------------------

    def __repr__(self):
        n = len(self._files)
        if n == 1:
            return f"destrat('{self._files[0]}')"
        return f"destrat([{n} files])"

    def __len__(self):
        return len(self._files)


__all__ = ['destrat']
