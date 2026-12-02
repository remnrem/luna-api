# Result databases, destrat and Parquet (lunapi 1.9)

lunapi can persist Luna output in two result-database formats:

| format | what it is | write | read |
|---|---|---|---|
| `"duckdb"` | typed DuckDB result database (Luna typed-results schema) | **default** for persisted writes in lunapi 1.9 | yes |
| `"sqlite"` | the original Luna SQLite (destrat) database | explicit `format="sqlite"` | yes |

Both formats hold the same logical content: individuals, commands, strata
(factors and levels, including epochs `E` and intervals `T`) and variables.
DuckDB stores declared column types (`BIGINT`, `DOUBLE`, `BOOLEAN`,
`VARCHAR`); SQLite stores values with SQLite's dynamic types, so, for
example, a whole-valued real can come back as an integer and booleans come
back as `0`/`1`.

## Format rules

* **Writes** use one resolver (`lunapi.resultdb.resolve_format`): `None`
  means the default (`"duckdb"`), otherwise `"sqlite"` or `"duckdb"`
  (case-insensitive). Anything else raises `ResultFormatError` *before* any
  file is opened or truncated.
* **No silent fallback.** In a build without DuckDB support, the default
  raises `FormatUnavailableError`; pass `format="sqlite"` explicitly.
  `lp.capabilities()` reports what the build supports.
* **Reads** detect the format from the file header, never from its suffix.
  `.db` is the convention for either format.
* **No append.** Attaching output to an existing path replaces that database.
* **In-memory evaluation** (`proj.proc()`, `inst.proc()`, `proc_parallel()`
  without `out_db`/`out_text`) never creates a file.
* The Luna command-line tools keep their existing defaults (`luna -o` writes
  SQLite); only the Python API default changed.

```python
import lunapi as lp
lp.capabilities()
# {'duckdb': True, 'duckdb_version': 'v2.0.1', 'parquet': True,
#  'read_formats': ('sqlite', 'duckdb'), 'write_formats': ('sqlite', 'duckdb'),
#  'default_format': 'duckdb', 'luna_version': ..., 'luna_base_revision': ...}
```

## Writing results

```python
p = lp.proj()
p.sample_list("study.lst")

# file output for per-individual evaluation
with p.output("results.db"):              # DuckDB (default)
    for i in range(1, p.nobs() + 1):
        p.inst(i).edf.eval_file("PSD sig=EEG spectrum")

p.output_attach("results.db", format="sqlite")   # or explicit SQLite
...
p.output_close()

# parallel: one database per worker slice (results-1.db, results-2.db, ...)
res = p.proc_parallel("PSD sig=EEG spectrum", workers=4, out_db="results")
res = p.proc_parallel("PSD sig=EEG spectrum", workers=4, out_db="results", db_format="sqlite")
res.out_paths          # slice files, in slice order
res.reader()           # destrat over all slices

# in-memory tables -> database (DataFrames, a ProcResult, or the native form)
p.write_db("copy.db")                          # current result cache
p.write_db("t.db", {"MYCMD: CH_E": df}, format="duckdb")
```

`write_db` tables need a text `ID` column; stratifying columns are named by
the strata key (`"CH_E"` → `CH`, `E`; intervals use `T1`, `T2` with key
`T1_T2`). Python values convert exactly: `bool` before `int`, integers as
64-bit (`ValueError` outside the int64 range, never rounded through
`float`), `None`/`NaN`/`pd.NA`/`NaT` as missing, text kept verbatim
(`"NA"`, `"."` and date strings stay text), NumPy scalars unwrapped; other
objects raise `TypeError`. Column names must be unique and all columns
equal length.

### Failures during file output

If `eval_file()` raises, the current individual's partial output is rolled
back, individuals committed before it are kept, and the output database is
**closed** (so it is readable and not locked). Evaluating further individuals
would therefore not be persisted, so:

* `proc_parallel(out_db=...)` stops that worker slice and reports the
  remaining individuals as errors (`"not run: output ... was closed"`);
* `luna.py -o/-d` stops and counts the remaining records as not
  processed;
* text output (`out_text`, `-t`) is reattached and continues.

## Reading results back

```python
p.import_db("results.db")            # all individuals, either format
p.import_db("results.db", ["s1", "s2"])  # a subset; one string = one ID; [] = nobody
p.strata()                               # tables, from the catalog
p.table("PSD", "CH_F")                   # reads this one table
```

`import_db` is **lazy**: it reads only the database's catalog (which
command/strata tables exist and how big they are), which takes a fraction of
a second whatever the file size. `strata()`, `commands()` and `variables()`
answer from the catalog; `table()` reads just the requested table from the
file, typed (`int64` or nullable `Int64`, `float64`, `bool`/`boolean`, text
as `object`) and without per-value Python objects for numbers. Rows come as
stored: for DuckDB, individuals in the order they were written, then write
order; for SQLite, the order the eager import gives. `p.table(cmd, strata,
sort=True)` orders them by ID, then the factor columns, instead (sorting costs
time and memory on very large tables). Either way, a stratum written twice
for one individual is one row, later values replacing earlier ones.

* **Load limit.** A table larger than `lunapi.resultdb.LOAD_LIMIT` values
  (rows × columns; default 100 million, roughly 1 GB) raises
  `ResultSizeError` before anything is read, naming its size and the
  alternatives (select IDs, `export_table` to Parquet, a filtered
  `destrat.get`). `p.table(cmd, strata, force=True)` reads it anyway;
  setting `LOAD_LIMIT = None` disables the check.
* **Eager import.** `p.import_db(path, load=True)` loads every table into the
  engine's in-memory result store, as lunapi 1.x did; it is checked against
  the same limit for the whole file (`force=True` overrides).
* **Snapshot.** The file is not held open or locked; it is reopened read-only
  for each `table()` call. If it is changed or removed after the import,
  `table()` raises `ResultChangedError`: import it again.
* Running commands (`p.proc()`, `p.eval()`) replaces the imported results, as
  before. `p.write_db(path)` with no tables copies the imported tables
  (within the load limit).
* `import_db` of a missing path raises `FileNotFoundError` instead of leaving
  an older cache looking like newly imported data.

## destrat: query without importing

`lp.destrat` reads one or more databases (paths, lists, glob patterns; SQLite
and DuckDB may be mixed) through Luna's native reader. It does not import the
whole database into pandas and does not touch the project's result cache.

```python
db = lp.destrat("results-*.db")
db.tables()                 # CMD, FACTORS, N_VARS, VARIABLES
db.vars("PSD"); db.dictionary("PSD"); db.ids(); db.commands()

db.get("PSD", r="CH F/11,15", v="PSD")                   # rows, with a level filter
db.get("PSD", r=["CH", "RUN"], c={"B": ["ALPHA", "SIGMA"]}, v="PSD")   # pivot B into columns
db.get("STATS", r="E CH", ids=["s1"])                    # epochs; one ID
db.get("ANNOTS", r="ANNOT INST T")                       # intervals, T = "start_stop"
```

* The requested factors must exactly match a stored stratum (`{CMD factors}
  = rows ∪ cols`); inputs without a match are skipped, and if none match a
  warning is issued and an empty DataFrame returned.
* `v=None` / `ids=None` mean all; an explicitly empty list selects nothing.
* Pivoted columns are named `VAR.F_L` (multiple column factors joined with
  `.`).
* When the same individual/stratum appears in more than one input, the last
  input wins.

## Parquet

Parquet export is native (no `pyarrow` or Python `duckdb` needed), from
either format:

Both live on the `destrat` reader, since both are file-to-file and never
touch the project (sample list, variables or result cache):

```python
db = lp.destrat("results.db")

# one stored table, exactly as stored: DuckDB streams it with its declared
# types, nothing is loaded into memory (the fast path for epoch-level tables)
db.export_table("psd.parquet", "PSD", ["CH", "F"], v="PSD")

# any destrat query (pivots, level filters, multiple/mixed inputs);
# materialized natively before writing
lp.destrat("results-*.db").to_parquet("alpha.parquet", "PSD",
                                          r="CH", c="B/ALPHA", v="PSD")
```

`export_table` takes a single input database. Its columns match
`proj.table()`: a variable with no values in the selected rows is left out
unless named in `v`. Rows are written in stored order; `sort=True` orders
them by ID then the factors, which costs time and memory (DuckDB holds a
sorted copy). `proj.export_parquet(database, output, command, strata,
variables, ids, sort)` remains as a compatibility alias for it.

The output must differ from every input (hard links and symlinks included);
a query that matches nothing is an error rather than an empty file, but an
exact-table export with no selected individuals writes a typed empty table.

## Command-line tools

```
luna.py study.lst -o out.db -s 'PSD sig=EEG'            # DuckDB (as luna -o; -d is an alias)
luna.py study.lst -o out.db --sqlite -s 'PSD sig=EEG'   # older SQLite format
luna.py study.lst -t outdir -s '...'               # text output (unchanged)

destrat.py out.db +PSD -r CH F -v PSD          # either format, mixed lists, globs
destrat.py out.db +PSD -r CH -c B --parquet psd.parquet
destrat.py out.db -d                               # dictionary
```

`-o`, `-d` and `-t` are mutually exclusive; `--sqlite` qualifies `-o` only. A *leading* `-d` (the native Luna dummy mode) is not supported by
`luna.py`. In `destrat.py`, `-d` remains the dictionary, and `-p N` sets the
number of decimals for floating-point text output only (integers, text and
Parquet output are unaffected).

## Changes in 1.9 and limitations

* New persisted output from the Python API is DuckDB unless `format="sqlite"`
  is given. Code that opens lunapi output with Python's `sqlite3` module
  should pass `format="sqlite"` or switch to `lp.destrat`.
* `lp.destrat` is now backed by the native reader for both formats; its old
  `sqlite3`-only implementation (and its private helpers) were removed.
  Epoch/interval queries (`r="E ..."`, `r="T ..."`) now work.
* `import_db` is lazy (catalog only; `table()` reads one table) and refuses
  tables over `resultdb.LOAD_LIMIT` values without `force=True`;
  `load=True` restores the eager import. Rows come as stored;
  `table(..., sort=True)` orders them by ID, then factors.
* Imported tables keep integer and boolean dtypes; code that relied on
  everything becoming `float64`/`object` may see `int64`, `Int64` or `bool`.
* `proc_parallel`/`procn` take `db_format=`; `ProcResult.out_format`,
  `.out_paths` and `.reader()` are new.
* `destrat.export_table()` (exact table) and `destrat.to_parquet()` (query)
  write Parquet; `proj.export_parquet()` is an alias of `export_table()`.
* File output evaluation clears `TAG` state per individual, as the Luna CLI
  does.
* Not supported: appending to an existing database, writing Parquet from the
  CLI `luna.py`, DuckDB in SQLite-only developer builds (`LUNAPI_DUCKDB=0`).
* The bundled DuckDB engine (v2.0.1) is statically linked with hidden
  symbols, so it coexists with a separately installed `duckdb` Python
  package; files written by one can be read by the other.
