"""Result databases (SQLite / typed DuckDB), destrat queries and Parquet export.

Fixtures are produced through the Python API itself from a small synthetic
EDF, once per format, so equivalent SQLite and DuckDB queries can be compared.
"""

import glob
import math
import os
import subprocess
import sys
import warnings

import numpy as np
import pandas as pd
import pytest

import lunapi as lp
from lunapi import lunapi0, resultdb
from lunapi.destrat import destrat

pytestmark = pytest.mark.skipif(not lunapi0.has_duckdb(), reason="DuckDB support not compiled in")

CMDS = (
    "STATS sig=EEG epoch & TAG RUN/A & PSD sig=EEG epoch-spectrum max=20 "
    "& TAG RUN/B & ANNOTS"
)


def _sample_list(tmp, edf, annot, ids=("s1", "s2")):
    path = tmp / "study.lst"
    path.write_text("".join(f"{i}\t{edf}\t{annot}\n" for i in ids))
    return path


def _evaluate_to(project, path, fmt, cmds=CMDS):
    project.output_attach(path, fmt)
    try:
        for n in range(1, project.nobs() + 1):
            project.reinit()  # as the file workers do: no TAG state carries over
            project.inst(n).edf.eval_file(cmds)
    finally:
        project.output_close()
    return str(path)


@pytest.fixture(scope="module")
def dbs(tmp_path_factory, tmp_edf, tmp_annot, lp):
    tmp = tmp_path_factory.mktemp("results")
    lp.silence(True)
    lp.sample_list(str(_sample_list(tmp, tmp_edf, tmp_annot)))
    out = {
        "sqlite": _evaluate_to(lp, tmp / "out.db", "sqlite"),
        # A DuckDB file deliberately using the legacy .db suffix: formats are
        # recognised from headers, never from names.
        "duckdb": _evaluate_to(lp, tmp / "out-duck.db", "duckdb"),
    }
    lp.clear()
    return out


def _numeric_equal(a, b):
    """Equivalent values, allowing SQLite integer storage of whole reals."""
    assert list(a.columns) == list(b.columns)
    assert len(a) == len(b)
    for col in a.columns:
        x, y = a[col], b[col]
        if pd.api.types.is_numeric_dtype(x) and pd.api.types.is_numeric_dtype(y):
            np.testing.assert_allclose(x.astype(float).to_numpy(), y.astype(float).to_numpy(), rtol=1e-12, equal_nan=True)
        else:
            assert x.astype(object).where(x.notna(), None).tolist() == y.astype(object).where(y.notna(), None).tolist(), col


# ---------------------------------------------------------------------------
# capabilities, defaults, format resolution
# ---------------------------------------------------------------------------

def test_capabilities_report_duckdb_and_parquet():
    caps = lp.capabilities()
    assert caps["duckdb"] and caps["parquet"]
    assert caps["duckdb_version"] == "v2.0.1"
    assert caps["default_format"] == "duckdb"
    assert set(caps["read_formats"]) == {"sqlite", "duckdb"}


def test_default_output_is_duckdb_and_sqlite_is_explicit(dbs, lp, tmp_path):
    assert resultdb.detect_format(dbs["duckdb"]) == "duckdb"
    assert resultdb.detect_format(dbs["sqlite"]) == "sqlite"
    path = tmp_path / "default.db"
    lp.output_attach(path)  # no format: the 1.9 default
    lp.output_close()
    assert resultdb.detect_format(path) == "duckdb"


@pytest.mark.parametrize("fmt", ["duckdb", "sqlite"])
def test_attaching_output_replaces_never_appends(lp, tmp_path, tmp_edf, tmp_annot, fmt):
    lp.sample_list(str(_sample_list(tmp_path, tmp_edf, tmp_annot)))
    path = tmp_path / "replace.db"
    for n in (1, 2):
        lp.output_attach(path, fmt)
        lp.inst(n).edf.eval_file("STATS sig=EEG")
        lp.output_close()
    assert destrat(path).ids() == ["s2"]
    lp.clear()


def test_unknown_format_is_rejected_before_touching_files(lp, tmp_path):
    path = tmp_path / "keep.db"
    path.write_bytes(b"precious")
    with pytest.raises(resultdb.ResultFormatError):
        lp.output_attach(path, "parquet")
    with pytest.raises(resultdb.ResultFormatError):
        lp.write_db(path, {"X: BL": pd.DataFrame({"ID": ["a"], "V": [1]})}, format="csv")
    with pytest.raises(Exception):
        lp.eng.output_attach(str(path), "bogus")  # raw binding validates too
    assert path.read_bytes() == b"precious"


def test_missing_duckdb_support_fails_clearly_without_fallback(monkeypatch):
    monkeypatch.setattr(resultdb, "has_duckdb", lambda: False)
    with pytest.raises(resultdb.FormatUnavailableError, match="format='sqlite'"):
        resultdb.resolve_format(None)
    assert resultdb.resolve_format("sqlite") == "sqlite"


def test_raw_binding_default_matches_python_default():
    import inspect  # noqa: F401  (pybind signatures are in the docstring)
    assert 'format: str = \'duckdb\'' in lunapi0.luna.output_attach.__doc__
    assert resultdb.DEFAULT_FORMAT == "duckdb"


# ---------------------------------------------------------------------------
# value conversion, write_db / import_db round trips
# ---------------------------------------------------------------------------

BIG = [2 ** 31 + 7, 2 ** 53 + 1, -(2 ** 63), 2 ** 63 - 1]


def _typed_tables():
    t = pd.DataFrame({
        "SMALL": [1, -2, 3, 4],
        "BIG": BIG,
        "FLAG": [True, False, True, np.bool_(False)],
        "REAL": [0.5, 1.0, np.float64(2.25), np.nan],
        "TEXT": ["NA", ".", "2026-01-01 12:00:00", "x"],
        "INTNA": pd.array([1, None, 2 ** 40, 3], dtype="Int64"),
        "CH": ["C3", "C4", "C3", "C4"],
        "E": [1, 1, 2, 2],
        "ID": ["a", "a", "b", "b"],     # deliberately not first
    })
    iv = pd.DataFrame({
        "ID": ["a", "a"],
        "T1": [0, 2 ** 53 + 3],
        "T2": [30 * 10 ** 9, 2 ** 53 + 10],
        "X": [1.5, 2.5],
    })
    other = pd.DataFrame({"ID": ["a", "b"], "CH": ["C3", "C3"], "SMALL": ["text", "values"]})
    return {"MYCMD: CH_E": t, ("IV", "T1_T2"): iv, "OTHER: CH": other}


@pytest.mark.parametrize("fmt", ["duckdb", "sqlite"])
def test_typed_round_trip_through_write_db_and_import_db(lp, tmp_path, fmt):
    path = tmp_path / f"typed.{fmt}"
    lp.write_db(path, _typed_tables(), format=fmt)
    assert resultdb.detect_format(path) == fmt

    ids = lp.import_db(path)
    assert sorted(ids) == ["a", "b"]
    t = lp.table("MYCMD", "CH_E").sort_values(["ID", "E", "CH"]).reset_index(drop=True)
    assert t["BIG"].dtype == np.int64
    assert t["BIG"].tolist() == BIG                       # exact above 2^53
    assert t["SMALL"].tolist() == [1, -2, 3, 4]
    assert t["INTNA"].dtype == "Int64"                    # nullable, not float
    assert t["INTNA"].isna().tolist() == [False, True, False, False]
    assert t.loc[2, "INTNA"] == 2 ** 40
    assert t["TEXT"].tolist() == ["NA", ".", "2026-01-01 12:00:00", "x"]  # text is not guessed
    assert t["REAL"].iloc[:3].tolist() == [0.5, 1.0, 2.25] and math.isnan(t["REAL"].iloc[3])
    if fmt == "duckdb":
        assert t["FLAG"].dtype == bool
        assert t["FLAG"].tolist() == [True, False, True, False]
    else:  # SQLite has no boolean type
        assert t["FLAG"].tolist() == [1, 0, 1, 0]

    iv = lp.table("IV", "T1_T2")
    assert iv["T1"].tolist() == [0, 2 ** 53 + 3]
    assert iv["T2"].tolist() == [30 * 10 ** 9, 2 ** 53 + 10]
    # same variable name, different type, in an unrelated table
    assert lp.table("OTHER", "CH")["SMALL"].tolist() == ["text", "values"]

    # import -> DataFrame -> write_db -> import again is exact
    again = tmp_path / f"again.{fmt}"
    lp.write_db(again, format=fmt)
    lp.import_db(again)
    t2 = lp.table("MYCMD", "CH_E").sort_values(["ID", "E", "CH"]).reset_index(drop=True)
    assert t2["BIG"].tolist() == BIG
    assert t2["INTNA"].isna().tolist() == [False, True, False, False]


def test_write_db_rejects_bad_values_and_shapes_without_touching_file(lp, tmp_path):
    path = tmp_path / "keep.duckdb"
    path.write_bytes(b"precious")
    bad = [
        ({"X: BL": (["ID", "V"], [["a"], [2 ** 63]])}, ValueError),          # > int64
        ({"X: BL": (["ID", "V"], [["a"], [pd.Timestamp("2026-01-01")]])}, TypeError),
        ({"X: BL": (["ID", "V"], [["a", "b"], [1]])}, ValueError),            # unequal
        ({"X: BL": (["ID", "ID"], [["a"], ["b"]])}, ValueError),              # duplicate
        ({"X: BL": (["ID", "V"], [["a"]])}, ValueError),                     # missing column
        ({"X: BL": (["ID", "V"], "ab")}, TypeError),                          # not columns
    ]
    for tables, exc in bad:
        with pytest.raises(exc):
            lp.write_db(path, tables)
    assert path.read_bytes() == b"precious"


def test_inject_table_keeps_bool_and_int64(lp):
    lp.eng.inject_table("INJ", "BL", ["ID", "B", "I", "M"],
                        [["x", "y"], [True, False], [2 ** 60, -1], [None, pd.NA]])
    t = lp.table("INJ", "BL")
    assert t["B"].dtype == bool and t["B"].tolist() == [True, False]
    assert t["I"].tolist() == [2 ** 60, -1] and t["I"].dtype == np.int64
    assert t["M"].isna().all()
    with pytest.raises(ValueError):
        lp.eng.inject_table("INJ", "BL", ["ID", "I"], [["x"], [-(2 ** 63) - 1]])


def test_frame_conversion_never_routes_integers_through_float():
    df = resultdb.frame_from_columns(["ID", "N", "M", "X"],
                                     [["a", "b"], [2 ** 62 + 1, 5], [None, 2 ** 62 + 3], [1, 2.5]])
    assert df["N"].dtype == np.int64 and df["N"].tolist() == [2 ** 62 + 1, 5]
    assert df["M"].dtype == "Int64" and df["M"].iloc[1] == 2 ** 62 + 3
    assert df["X"].dtype == np.float64


def test_import_db_selection_and_missing_path(lp, dbs, tmp_path):
    lp.import_db(dbs["duckdb"])
    assert set(lp.table("STATS", "CH")["ID"]) == {"s1", "s2"}
    assert lp.import_db(dbs["duckdb"], "s2") == ["s2"]                # one string = one ID
    assert set(lp.table("STATS", "CH")["ID"]) == {"s2"}
    assert sorted(lp.import_db(dbs["sqlite"], ["s1", "s2"])) == ["s1", "s2"]
    assert lp.import_db(dbs["duckdb"], []) == []                       # explicitly nobody
    assert lp.empty_result_set()
    lp.import_db(dbs["sqlite"])
    with pytest.raises(FileNotFoundError):
        lp.import_db(tmp_path / "missing.duckdb")
    assert not lp.empty_result_set()                                   # stale results kept, but not presented as new


# ---------------------------------------------------------------------------
# destrat reader: metadata and queries across formats
# ---------------------------------------------------------------------------

def test_metadata_agrees_across_formats(dbs):
    a, b = destrat(dbs["sqlite"]), destrat(dbs["duckdb"])
    assert a.formats == {dbs["sqlite"]: "sqlite"} and b.formats == {dbs["duckdb"]: "duckdb"}
    pd.testing.assert_frame_equal(a.tables(), b.tables())
    assert ("STATS", "CH,E") in set(zip(a.tables().CMD, a.tables().FACTORS))
    assert a.ids() == b.ids() == ["s1", "s2"]
    # (API file evaluation also records TAG executions; compare data commands)
    assert set(a.commands()) >= {"STATS", "PSD", "ANNOTS"} <= set(b.commands())
    # written variables; a typed DuckDB catalog also declares unwritten ones
    assert set(a.vars("PSD").VAR) == {"NE", "PSD", "RELPSD"} <= set(b.vars("PSD").VAR)
    d = b.dictionary("+STATS")
    assert list(d.columns) == ["FILE", "CMD", "VAR", "LABEL"] and (d.CMD == "STATS").all()


@pytest.mark.parametrize("query", [
    dict(cmd="STATS", r="CH"),
    dict(cmd="+STATS", r="E CH", v="MEAN N"),
    dict(cmd="PSD", r=["CH", "RUN"], c={"B": ["ALPHA", "SIGMA"]}, v=["PSD", "RELPSD"]),
    dict(cmd="PSD", r="CH F/2,10.5 RUN", v="PSD"),
    dict(cmd="PSD", r="E CH B/DELTA RUN", v="PSD", ids="s2"),
    dict(cmd="ANNOTS", r="ANNOT INST T RUN", v=["START", "STOP"]),
    dict(cmd="ANNOTS", r="ANNOT RUN", c="INST"),
])
def test_equivalent_queries_agree_between_sqlite_and_duckdb(dbs, query):
    q = dict(query)
    cmd = q.pop("cmd")
    a = destrat(dbs["sqlite"]).get(cmd, **q)
    b = destrat(dbs["duckdb"]).get(cmd, **q)
    assert not a.empty
    _numeric_equal(a, b)


def test_query_shapes_and_types(dbs):
    db = destrat(dbs["duckdb"])
    e = db.get("STATS", r="E CH", v=["N", "MEAN"])
    assert list(e.columns) == ["ID", "E", "CH", "N", "MEAN"]          # v order kept
    assert e["E"].dtype == np.int64 and e["N"].dtype == np.int64
    assert e.groupby("ID").size().tolist() == [4, 4]
    p = db.get("PSD", r="CH RUN", c="B/ALPHA,SIGMA", v="PSD")
    assert list(p.columns) == ["ID", "CH", "RUN", "PSD.B_ALPHA", "PSD.B_SIGMA"]
    t = db.get("ANNOTS", r="ANNOT INST T RUN", v="START")
    assert t["T"].str.match(r"^\d+_\d+$").all()                       # native time-points
    f = db.get("PSD", r="CH F RUN", v="PSD")
    assert f["F"].dtype == np.float64                                  # numeric factor levels


def test_id_and_variable_selection_rules(dbs):
    db = destrat([dbs["duckdb"]])
    assert set(db.get("STATS", r="CH", ids="s1").ID) == {"s1"}
    assert set(db.get("STATS", r="CH", ids=["s1", "s2"]).ID) == {"s1", "s2"}
    assert set(db.get("STATS", r="CH", ids="s1 s2").ID) == {"s1", "s2"}   # documented split
    none = db.get("STATS", r="CH", ids=[])
    assert none.empty and "ID" in none.columns
    assert db.get("STATS", r="CH", v=[]).empty
    assert db.get("STATS", r="CH", ids=["nobody"]).empty
    with pytest.warns(UserWarning, match="No matching strata"):
        assert db.get("STATS", r="CH NOSUCH").empty
    with pytest.raises(ValueError):
        db.get("STATS", r="CH", c="CH")


def test_globs_multiple_and_mixed_format_inputs(dbs, lp, tmp_path, tmp_edf, tmp_annot):
    # a third subject in a separate SQLite file, mixed with the DuckDB file
    lp.sample_list(str(_sample_list(tmp_path, tmp_edf, tmp_annot, ids=("s3",))))
    extra = _evaluate_to(lp, tmp_path / "extra.db", "sqlite")
    lp.clear()
    mixed = destrat([dbs["duckdb"], extra])
    assert mixed.formats[extra] == "sqlite"
    got = mixed.get("STATS", r="CH", v="MEAN")
    assert got.ID.tolist() == ["s1", "s2", "s3"]
    one = destrat(dbs["duckdb"]).get("STATS", r="CH", v="MEAN")
    assert got.MEAN.iloc[0] == one.MEAN.iloc[0]
    by_glob = destrat(os.path.join(os.path.dirname(dbs["sqlite"]), "out*.db"))
    assert len(by_glob) == 2


def test_reader_does_not_touch_engine_results(dbs, lp):
    lp.eng.inject_table("KEEP", "BL", ["ID", "V"], [["x"], [1]])
    destrat(dbs["duckdb"]).get("STATS", r="CH")
    assert lp.table("KEEP", "BL")["V"].tolist() == [1]


# ---------------------------------------------------------------------------
# Parquet
# ---------------------------------------------------------------------------

@pytest.fixture
def pq():
    return pytest.importorskip("pyarrow.parquet")


@pytest.fixture
def pa():
    return pytest.importorskip("pyarrow")


def test_exact_table_parquet_from_duckdb_keeps_declared_types(lp, tmp_path, pq, pa):
    db = tmp_path / "typed.duckdb"
    lp.write_db(db, _typed_tables(), format="duckdb")
    out = tmp_path / "typed.parquet"
    destrat(db).export_table(out, "MYCMD", ["E", "CH"])
    t = pq.read_table(out)
    schema = {f.name: f.type for f in t.schema}
    assert schema["BIG"] == pa.int64() and schema["FLAG"] == pa.bool_()
    assert schema["TEXT"] == pa.string() and schema["E"] == pa.int64()
    df = t.to_pandas()
    assert sorted(df["BIG"].tolist()) == sorted(BIG)
    assert df["TEXT"].tolist().count("NA") == 1                         # text, not null
    assert df["INTNA"].isna().sum() == 1
    # intervals above 2^53 as T1/T2 endpoints, exactly
    destrat(db).export_table(tmp_path / "iv.parquet", "IV", "T", sort=True)
    iv = pq.read_table(tmp_path / "iv.parquet").to_pandas()
    assert iv["T1"].tolist() == [0, 2 ** 53 + 3]
    # subject/variable filters and typed empty extracts
    destrat(db).export_table(tmp_path / "sel.parquet", "MYCMD", "CH_E", v="BIG", ids=["b"])
    sel = pq.read_table(tmp_path / "sel.parquet")
    assert sel.column_names == ["ID", "CH", "E", "BIG"] and set(sel.column("ID").to_pylist()) == {"b"}
    destrat(db).export_table(tmp_path / "empty.parquet", "MYCMD", "CH_E", ids=[])
    empty = pq.read_table(tmp_path / "empty.parquet")
    assert empty.num_rows == 0 and {f.name: f.type for f in empty.schema}["FLAG"] == pa.bool_()


@pytest.mark.parametrize("fmt", ["duckdb", "sqlite"])
def test_export_table_drops_unwritten_variables_and_sorts_on_request(lp, tmp_path, pq, fmt):
    df = pd.DataFrame({"ID": ["b", "a", "a"], "CH": ["C4", "C4", "C3"],
                       "A": [1.0, 2.0, 3.0], "B": [np.nan] * 3})
    db = lp.write_db(tmp_path / f"n.{fmt}", {"MY: CH": df}, format=fmt)
    rd = lambda out: pq.read_table(out).to_pandas()
    t = rd(destrat(db).export_table(tmp_path / "a.parquet", "MY", "CH"))
    assert list(t.columns) == ["ID", "CH", "A"]                       # B never written
    lp.import_db(db)
    pd.testing.assert_frame_equal(t, lp.table("MY", "CH"))            # stored order
    s = rd(destrat(db).export_table(tmp_path / "s.parquet", "MY", "CH", sort=True))
    assert s[["ID", "CH"]].values.tolist() == [["a", "C3"], ["a", "C4"], ["b", "C4"]]
    pd.testing.assert_frame_equal(s, lp.table("MY", "CH", sort=True))
    if fmt == "duckdb":  # declared but unwritten: kept when named, or for a typed empty file
        assert rd(destrat(db).export_table(tmp_path / "v.parquet", "MY", "CH", v="A B"))["B"].isna().all()
        assert "B" in pq.read_table(destrat(db).export_table(tmp_path / "e.parquet", "MY", "CH", ids=[])).column_names


def test_exact_table_parquet_from_sqlite(dbs, lp, tmp_path, pq):
    out = tmp_path / "stats.parquet"
    # proj.export_parquet is kept as a compatibility alias of export_table
    lp.export_parquet(dbs["sqlite"], out, "STATS", "CH", variables=["NE", "MEAN"])
    df = pq.read_table(out).to_pandas()
    assert set(df.columns) == {"ID", "CH", "NE", "MEAN"} and len(df) == 2


def test_export_table_needs_no_project_and_one_input(dbs, lp, tmp_path, pq):
    lp.eng.inject_table("KEEP", "BL", ["ID", "V"], [["x"], [1]])
    lp.var("keepme", "1")
    out = destrat(dbs["duckdb"]).export_table(tmp_path / "s.parquet", "+STATS", "CH", v="MEAN NE")
    assert pq.read_table(out).column_names == ["ID", "CH", "MEAN", "NE"]
    assert lp.table("KEEP", "BL")["V"].tolist() == [1] and lp.var("keepme") == "1"
    with pytest.raises(ValueError, match="single input"):
        destrat([dbs["duckdb"], dbs["sqlite"]]).export_table(tmp_path / "m.parquet", "STATS", "CH")
    with pytest.raises(ValueError):
        destrat(dbs["duckdb"]).export_table(tmp_path / "n.parquet", "STATS", "NOSUCH")
    lp.clear_vars("keepme")


def test_query_parquet_matches_get_with_pivots_and_mixed_inputs(dbs, tmp_path, pq):
    db = destrat([dbs["sqlite"], dbs["duckdb"]])
    q = dict(r="CH RUN", c="B/ALPHA,SIGMA", v="PSD")
    out = db.to_parquet(tmp_path / "pivot.parquet", "PSD", **q)
    got = pq.read_table(out).to_pandas()
    _numeric_equal(got, db.get("PSD", **q))
    with pytest.raises(Exception):
        db.to_parquet(tmp_path / "none.parquet", "PSD", r="NOSUCH")


def test_parquet_paths_and_aliasing(dbs, lp, tmp_path, pq):
    odd = tmp_path / "dir with 'quote' é"
    odd.mkdir()
    out = destrat(dbs["duckdb"]).to_parquet(odd / "out file.parquet", "STATS", r="CH")
    assert pq.read_table(out).num_rows == 2
    with pytest.raises(Exception, match="differ"):
        destrat(dbs["duckdb"]).export_table(dbs["duckdb"], "STATS", "CH")
    link = tmp_path / "alias.duckdb"
    os.link(dbs["duckdb"], link)
    with pytest.raises(Exception, match="differ"):
        destrat(dbs["duckdb"]).to_parquet(link, "STATS", r="CH")


def test_destrat_cli_parquet_precision_and_dictionary(dbs, tmp_path, capsys, pq):
    from lunapi import destrat_cli
    out = tmp_path / "cli.parquet"
    assert destrat_cli.main([dbs["duckdb"], "+STATS", "-r", "CH", "-v", "MEAN", "NE", "--parquet", str(out)]) == 0
    full = pq.read_table(out).to_pandas()
    assert destrat_cli.main([dbs["duckdb"], "+STATS", "-r", "CH", "-v", "MEAN", "NE", "-p2"]) == 0
    text = capsys.readouterr().out.splitlines()
    assert text[0].split("\t") == ["ID", "CH", "MEAN", "NE"]
    mean, n = text[1].split("\t")[2:]
    assert mean == f"{full.MEAN.iloc[0]:.2f}" and n == str(full.NE.iloc[0])  # -p: floats only
    assert full.MEAN.iloc[0] != round(full.MEAN.iloc[0], 2)                   # Parquet unrounded
    assert destrat_cli.main([dbs["sqlite"], "-d"]) == 0
    assert "LABEL" in capsys.readouterr().out
    assert destrat_cli.main([dbs["sqlite"], dbs["duckdb"]]) == 0              # mixed summary


# ---------------------------------------------------------------------------
# lifecycle and parallel file output
# ---------------------------------------------------------------------------

def _id_list(tmp, edf, annot):
    # ACF lag=^ takes the ID: 'bad' is not an integer lag, so it fails in eval
    path = tmp / "ids.lst"
    path.write_text(f"10\t{edf}\t{annot}\nbad\t{edf}\t{annot}\n20\t{edf}\t{annot}\n")
    return path


FAILING = "STATS sig=EEG & ACF sig=EEG lag=^"


def test_failed_file_evaluation_rolls_back_and_closes(lp, tmp_path, tmp_edf, tmp_annot):
    lp.sample_list(str(_id_list(tmp_path, tmp_edf, tmp_annot)))
    path = tmp_path / "life.duckdb"
    lp.output_attach(path)
    lp.reinit()
    lp.inst(1).edf.eval_file(FAILING)
    lp.reinit()
    with pytest.raises(RuntimeError, match="lag"):
        lp.inst(2).edf.eval_file(FAILING)
    # output is closed: the file is readable and holds the committed subject only
    assert destrat(path).ids() == ["10"]
    assert not destrat(path).get("ACF", r="CH LAG").empty
    # memory evaluation works afterwards in the same process
    res = lp.inst(1).proc("STATS sig=EEG")
    assert "STATS: CH" in res
    # the file can be renamed/removed after close (no hidden lock)
    os.replace(path, tmp_path / "moved.duckdb")
    os.remove(tmp_path / "moved.duckdb")
    lp.clear()


@pytest.mark.parametrize("fmt,suffix", [(None, ".db"), ("sqlite", ".db")])  # always .db; format from header
def test_parallel_out_db_formats_and_failure_policy(lp, tmp_path, tmp_edf, tmp_annot, fmt, suffix):
    lp.sample_list(str(_id_list(tmp_path, tmp_edf, tmp_annot)))
    prefix = tmp_path / "par"
    res = lp.proc_parallel(FAILING, workers=1, out_db=prefix, db_format=fmt, progress=False)
    assert res.out_format == (fmt or "duckdb")
    assert [os.path.basename(p) for p in res.out_paths] == [f"par-1{suffix}"]
    assert resultdb.detect_format(res.out_paths[0]) == res.out_format
    errors = res.errors.set_index("ID")["Error"]
    assert "lag" in errors["bad"]
    assert "not run" in errors["20"]               # not silently "saved" to a closed writer
    assert res.reader().ids() == ["10"]
    lp.clear()


def test_parallel_out_db_one_file_per_slice(lp, tmp_path, tmp_edf, tmp_annot, pq):
    lp.sample_list(str(_sample_list(tmp_path, tmp_edf, tmp_annot, ids=("a", "b", "c", "d"))))
    res = lp.procn("STATS sig=EEG", workers=2, out_db=tmp_path / "s", progress=False)
    assert res.ok and len(res.out_paths) == 2 and len(set(res.out_paths)) == 2
    assert sorted(res.reader().ids()) == ["a", "b", "c", "d"]
    for i, p in enumerate(res.out_paths, start=1):   # separate per-worker Parquet
        destrat(p).export_table(tmp_path / f"s-{i}.parquet", "STATS", "CH")
    assert sum(pq.read_table(tmp_path / f"s-{i}.parquet").num_rows for i in (1, 2)) == 4
    with pytest.raises(resultdb.ResultFormatError):
        lp.proc_parallel("STATS", out_db=tmp_path / "x", db_format="csv", progress=False)
    with pytest.raises(ValueError):
        lp.proc_parallel("STATS", out_text=tmp_path / "t", db_format="sqlite", progress=False)
    lp.clear()


# ---------------------------------------------------------------------------
# luna.py output options
# ---------------------------------------------------------------------------

def test_luna_cli_output_policy():
    from lunapi.cli import CLIError, parse_args
    assert parse_args(["s.lst", "-o", "x.db", "-s", "STATS"]).output_format == "duckdb"
    assert parse_args(["s.lst", "-d", "x.db", "-s", "STATS"]).output_format == "duckdb"
    assert parse_args(["s.lst", "-o", "x.db", "--sqlite", "-s", "STATS"]).output_format == "sqlite"
    assert parse_args(["s.lst", "--sqlite", "-o", "x.db", "-s", "STATS"]).output_format == "sqlite"
    for bad in (["s.lst", "-o", "a", "-d", "b"], ["s.lst", "-d", "a", "-t", "b"],
                ["s.lst", "-d", "a", "--sqlite"], ["s.lst", "--sqlite"], ["-d", "s.lst"],
                ["s.lst", "--output", "a"], ["s.lst", "-o", "a", "--format", "sqlite"]):
        with pytest.raises(CLIError):
            parse_args(bad + ["-s", "STATS"])


def test_luna_cli_stops_db_output_after_failure(tmp_path, tmp_edf, tmp_annot, capsys):
    from lunapi import cli
    sl = _id_list(tmp_path, tmp_edf, tmp_annot)
    out = tmp_path / "cli.duckdb"
    assert cli.main([str(sl), "-d", str(out), "-s", FAILING]) == 1
    assert "not processed" in capsys.readouterr().err
    assert destrat(out).ids() == ["10"]


# ---------------------------------------------------------------------------
# coexistence with the separately installed Python duckdb package
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("order", ["duckdb-first", "lunapi-first"])
def test_coexists_with_python_duckdb(dbs, order):
    pytest.importorskip("duckdb")
    first, second = ("duckdb", "lunapi") if order == "duckdb-first" else ("lunapi", "duckdb")
    code = f"""
import {first}, {second}
import duckdb, lunapi
con = duckdb.connect()
assert con.execute("select 42").fetchone()[0] == 42
db = lunapi.destrat({dbs['duckdb']!r})
df = db.get("STATS", r="CH", v="MEAN")
ro = duckdb.connect({dbs['duckdb']!r}, read_only=True)
assert ro.execute("select count(*) from luna_individuals").fetchone()[0] == 2
assert len(df) == 2
print("ok")
"""
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().endswith("ok")
