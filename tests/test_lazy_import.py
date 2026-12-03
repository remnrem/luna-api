"""Lazy import_db: catalog-only import, typed one-table reads, the load guard.

The lazy path must give the same tables as the eager (load=True) import,
which fills the engine's result cache, up to row order: lazy rows come as
stored (SQLite: in the eager order), or sorted by ID then factors on request.
"""

import os

import numpy as np
import pandas as pd
import pytest

import lunapi
from lunapi import lunapi0, resultdb

pytestmark = pytest.mark.skipif(not lunapi0.has_duckdb(), reason="DuckDB support not compiled in")

CMDS = (
    "STATS sig=EEG epoch & TAG RUN/A & PSD sig=EEG epoch-spectrum max=20 "
    "& TAG RUN/B & ANNOTS & HYPNO"
)


def _sample_list(tmp, edf, annot, ids=("s1", "s2")):
    path = tmp / "study.lst"
    path.write_text("".join(f"{i}\t{edf}\t{annot}\n" for i in ids))
    return path


def _evaluate_to(project, path, fmt, cmds=CMDS):
    project.output_attach(path, fmt)
    try:
        for n in range(1, project.nobs() + 1):
            project.reinit()
            project.inst(n).edf.eval_file(cmds)
    finally:
        project.output_close()
    return str(path)


@pytest.fixture(scope="module")
def dbs(tmp_path_factory, tmp_edf, tmp_annot, lp):
    tmp = tmp_path_factory.mktemp("lazy")
    lp.silence(True)
    lp.sample_list(str(_sample_list(tmp, tmp_edf, tmp_annot)))
    out = {fmt: _evaluate_to(lp, tmp / f"out.{fmt}", fmt) for fmt in ("sqlite", "duckdb")}
    # the same command twice with the same levels: repeated rows that merge
    out["repeat"] = _evaluate_to(lp, tmp / "repeat.duckdb", "duckdb",
                                 "STATS sig=EEG epoch & STATS sig=EEG epoch")
    lp.clear()
    return out


def _sorted(df, strata):
    keys = ["ID"] + ([] if strata == "BL" else strata.split("_"))
    return df.sort_values(keys, kind="stable").reset_index(drop=True)


def _snapshot(lp):
    st = lp.strata()
    out = {}
    for cmd, strata in ([] if st is None else st.itertuples(index=False)):
        out[(cmd, strata)] = (lp.table(cmd, strata), lp.variables(cmd, strata))
    return st, lp.commands(), out


@pytest.mark.parametrize("fmt", ["duckdb", "sqlite", "repeat"])
@pytest.mark.parametrize("ids", [None, ["s2"]])
def test_lazy_tables_equal_eager_import(lp, dbs, fmt, ids):
    lp.silence(True)
    assert lp.import_db(dbs[fmt], ids, load=True) == lp.import_db(dbs[fmt], ids)
    lazy = _snapshot(lp)
    lp.import_db(dbs[fmt], ids, load=True)
    eager = _snapshot(lp)
    assert lazy[0].equals(eager[0]) and lazy[1].equals(eager[1])
    assert lazy[2].keys() == eager[2].keys() and eager[2]
    for key, (et, ev) in eager[2].items():
        lt, lv = lazy[2][key]
        assert lv == ev, key
        if fmt == "sqlite":  # same reader as the eager import: same order
            pd.testing.assert_frame_equal(lt, et, check_exact=True)
        pd.testing.assert_frame_equal(_sorted(lt, key[1]), _sorted(et, key[1]), check_exact=True)
        if ids:
            assert set(lt["ID"]) == set(ids)
    lp.import_db(dbs[fmt], ids)
    for key, (et, _) in eager[2].items():
        pd.testing.assert_frame_equal(lp.table(*key, sort=True), _sorted(et, key[1]), check_exact=True)


def test_lazy_rows_are_stored_order_unless_sorted(lp, dbs):
    lp.import_db(dbs["duckdb"])
    keys = ["ID", "CH", "E", "F", "RUN"]
    t = lp.table("PSD", "CH_E_F_RUN")
    assert t["ID"].tolist() == sorted(t["ID"])  # written one individual at a time
    s = lp.table("PSD", "CH_E_F_RUN", sort=True)
    assert s.equals(s.sort_values(keys).reset_index(drop=True))
    assert s.equals(t.sort_values(keys).reset_index(drop=True))
    assert s["E"].dtype == "int64" and s["F"].dtype == "float64"


@pytest.mark.parametrize("fmt", ["duckdb", "sqlite"])
def test_typed_values_round_trip_lazily(lp, tmp_path, fmt):
    df = pd.DataFrame({
        "ID": ["b", "a", "a", "c"],
        "CH": ["C4", "C3", "C4", "C3"],
        "N": pd.array([1, None, 3, 2**40], dtype="Int64"),
        "X": [0.5, np.nan, 2.25, -1.0],
        "OK": [True, False, True, False],
        "S": ["x", None, "NA", "."],
    })
    path = lp.write_db(tmp_path / f"typed.{fmt}", {"MY: CH": df}, format=fmt)
    lp.import_db(path, load=True)
    eager = lp.table("MY", "CH")
    lp.import_db(path)
    lazy = lp.table("MY", "CH", sort=True)
    pd.testing.assert_frame_equal(lazy, _sorted(eager, "CH"), check_exact=True)
    assert lazy["ID"].tolist() == ["a", "a", "b", "c"]
    assert str(lazy["N"].dtype) == "Int64"
    if fmt == "duckdb":
        assert lazy["OK"].dtype == "bool"
    assert lazy["S"].tolist()[1:] == ["NA", "x", "."]


def test_catalog_lists_without_loading_and_selects_nobody(lp, dbs):
    assert lp.import_db(dbs["duckdb"], []) == []
    assert lp.empty_result_set() and lp.strata() is None
    ids = lp.import_db(dbs["duckdb"], "s1")
    assert ids == ["s1"]
    info = lp._results().info("PSD", "CH_E_F_RUN")
    assert info["rows"] == len(lp.table("PSD", "CH_E_F_RUN"))
    assert info["factors"] == ["CH", "E", "F", "RUN"]
    assert lp.table("PSD", "NOPE").empty
    assert lp.variables("PSD", "NOPE") == []


def test_load_limit_refuses_large_tables_and_imports(lp, dbs, monkeypatch):
    lp.import_db(dbs["duckdb"])
    rows = lp._results().info("PSD", "CH_E_F_RUN")["rows"]
    monkeypatch.setattr(resultdb, "LOAD_LIMIT", rows)  # below rows x columns
    with pytest.raises(resultdb.ResultSizeError, match="force=True"):
        lp.table("PSD", "CH_E_F_RUN")
    assert len(lp.table("PSD", "CH_E_F_RUN", force=True)) == rows
    assert lp.table("PSD", "CH_RUN") is not None  # small tables still load
    with pytest.raises(resultdb.ResultSizeError):
        lp.import_db(dbs["duckdb"], load=True)
    assert lp._results() is not None  # the refused import changed nothing
    lp.import_db(dbs["duckdb"], load=True, force=True)
    assert lp._results() is None and not lp.empty_result_set()
    monkeypatch.setattr(resultdb, "LOAD_LIMIT", None)
    lp.import_db(dbs["duckdb"])
    assert len(lp.table("PSD", "CH_E_F_RUN")) == rows


def test_changed_file_is_an_error(lp, dbs, tmp_path):
    import shutil
    path = tmp_path / "copy.duckdb"
    shutil.copy(dbs["duckdb"], path)
    lp.import_db(path)
    lp.table("STATS", "CH")
    shutil.copy(dbs["repeat"], path)
    with pytest.raises(resultdb.ResultChangedError):
        lp.table("STATS", "CH")
    os.remove(path)
    with pytest.raises(resultdb.ResultChangedError):
        lp.table("STATS", "CH")


def test_running_commands_replaces_lazy_results(lp, dbs, rec):
    lp.import_db(dbs["duckdb"])
    assert lp._results() is not None
    lp.proc("STATS sig=EEG")  # empty sample list: no results, but a new run
    assert lp._results() is None
    lp.import_db(dbs["duckdb"])
    rec.proc("STATS sig=EEG")  # an instance has its own results
    assert lp._results() is not None


def test_write_db_copies_lazy_results(lp, dbs, tmp_path):
    lp.import_db(dbs["duckdb"])
    before = _snapshot(lp)
    out = lp.write_db(tmp_path / "copy.duckdb")
    lp.import_db(out)
    after = _snapshot(lp)
    assert before[0].equals(after[0])
    for key, (t, _) in before[2].items():
        pd.testing.assert_frame_equal(_sorted(after[2][key][0], key[1]), _sorted(t, key[1]), check_exact=True)


def test_eager_and_instance_tables_are_typed_without_object_columns(lp, rec):
    rec.proc("STATS sig=EEG epoch")
    t = rec.table("STATS", "CH_E")
    assert t["E"].dtype == "int64"
    assert all(t[c].dtype != object for c in t.columns if c not in ("ID", "CH"))


@pytest.mark.parametrize("fmt", ["duckdb", "sqlite"])
def test_repeated_rows_merge_and_missing_never_overwrites(lp, tmp_path, fmt):
    # (a, C3) written three times: A only, then B only, then A again.
    df = pd.DataFrame({
        "ID": ["a", "a", "b", "a"],
        "CH": ["C3", "C3", "C3", "C3"],
        "A": [1.0, np.nan, 7.0, 5.0],
        "B": [np.nan, 2.0, np.nan, np.nan],
    })
    path = lp.write_db(tmp_path / f"rep.{fmt}", {"MY: CH": df}, format=fmt)
    lp.import_db(path, load=True)
    eager = _sorted(lp.table("MY", "CH"), "CH")
    lp.import_db(path)
    for sort in (False, True):
        t = _sorted(lp.table("MY", "CH", sort=sort), "CH")
        pd.testing.assert_frame_equal(t, eager, check_exact=True)
        assert t["ID"].tolist() == ["a", "b"]
        assert t["A"].tolist() == [5.0, 7.0]  # a later value replaces
        assert t.loc[0, "B"] == 2.0           # a later missing value does not


def test_contiguous_repeats_merge_without_sorting(lp, tmp_path):
    """Repeats within one individual's stored rows (the hash-merge path)."""
    duckdb = pytest.importorskip("duckdb")
    df = pd.DataFrame({"ID": ["a", "b"], "CH": ["C3", "C3"], "A": [1.0, 7.0], "B": [np.nan, 3.0]})
    path = str(lp.write_db(tmp_path / "h.duckdb", {"MY: CH": df}))
    with duckdb.connect(path) as c:  # a: A only, then B only, then A again
        c.execute('CREATE TEMP TABLE x AS SELECT * FROM "MY__CH"')
        c.execute('INSERT INTO x SELECT 10, _indiv, _exec, CH, NULL, 2.0 FROM x WHERE _seq = 1')
        c.execute('INSERT INTO x SELECT 11, _indiv, _exec, CH, 5.0, NULL FROM x WHERE _seq = 1')
        c.execute('DELETE FROM "MY__CH"')
        c.execute('INSERT INTO "MY__CH" SELECT * FROM x ORDER BY _indiv, _seq')
    lp.import_db(path, load=True)
    eager = lp.table("MY", "CH")
    lp.import_db(path)
    for sort in (False, True):
        t = lp.table("MY", "CH", sort=sort)
        pd.testing.assert_frame_equal(t, eager, check_exact=True)
        assert t.to_dict("list") == {"ID": ["a", "b"], "CH": ["C3", "C3"], "A": [5.0, 7.0], "B": [2.0, 3.0]}


@pytest.mark.parametrize("ids", [None, ["i03", "i11", "i17"]])
def test_stored_order_survives_parallel_reads(lp, tmp_path, ids):
    """Several DuckDB row groups (read in parallel): rows stay in stored order.

    A join to the individuals table, or an IN list (rewritten into one), lost
    stored order on large tables; reads now look IDs up without a join.
    """
    pq = pytest.importorskip("pyarrow.parquet")
    rng = np.random.default_rng(7)
    order = [f"i{k:02d}" for k in rng.permutation(20)]
    n = 16000                                  # 320k rows: three row groups
    df = pd.DataFrame({"ID": np.repeat(order, n), "E": np.tile(rng.permutation(n) + 1, 20),
                       "X": rng.normal(size=20 * n)})
    path = lp.write_db(tmp_path / "big.duckdb", {"MY: E": df})
    want = df if ids is None else df[df["ID"].isin(ids)]
    want = want.reset_index(drop=True)
    lp.import_db(path, ids)
    for _ in range(3):
        t = lp.table("MY", "E", force=True)
        pd.testing.assert_frame_equal(t, want, check_exact=True)
        out = lunapi.destrat(path).export_table(tmp_path / "o.parquet", "MY", "E", ids=ids)
        pd.testing.assert_frame_equal(pq.read_table(out).to_pandas(), want, check_exact=True)
