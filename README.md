# lunapi

**Python interface to the [Luna](https://zzz.nyspi.org/luna/) C/C++ sleep-signal analysis engine.**

`lunapi` exposes the full Luna command set to Python, enabling scripted and notebook-based workflows for polysomnographic (PSG) data — using the same analytical core as the Luna command-line tool and the [Lunascope](https://github.com/Lorcan7274/lunascope) desktop application.

---

## Statement of Need

Large-scale sleep research increasingly requires processing thousands of PSG recordings programmatically, while maintaining the ability to inspect individual records interactively. Existing Python EEG libraries are general-purpose frameworks that lack dedicated sleep-analysis primitives. `lunapi` provides direct Python access to Luna's domain-specific command set — covering spectral analysis, sleep staging, annotation handling, artifact detection, connectivity, and more — without requiring users to leave the Python/notebook environment or learn the Luna command-line interface.

---

## Features

- **Full Luna command set** — run any Luna command (PSD, SPINDLES, SOAP, POPS, …) directly from Python and receive structured results as DataFrames
- **Project-level workflows** — load a sample list and execute commands across an entire cohort in a few lines
- **Per-recording access** — attach EDF and annotation files, extract raw signals and annotation events, insert or modify signals in memory
- **Structured output** — results returned as `pandas` DataFrames keyed by command and stratum
- **Result databases** — persist output as typed DuckDB (default in 1.9) or SQLite databases, query them with `destrat`, export to Parquet (see [docs/RESULTS.md](docs/RESULTS.md))
- **Sleep staging** — SOAP and POPS automated staging models accessible directly from Python
- **Visualization helpers** — hypnogram, PSD, spectrogram, and topographic map plotting for notebooks
- **NSRR Moonbeam** — download and attach recordings directly from the National Sleep Research Resource
- **GPA association modeling** — linear association analysis on cohort-level result matrices
- **Docker containers** — pre-built images with Luna, `lunapi`, and all dependencies

---

## Installation

`lunapi` is distributed as a binary wheel via PyPI (no compiler required):

```bash
pip install lunapi
```

Supported platforms: macOS (Intel & Apple Silicon), Linux (x86_64), Windows 10/11 (x86_64), Python 3.9–3.14.

Using a virtual environment is recommended:

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install lunapi
```

---

## Worked Example

### Single-recording workflow

```python
import lunapi as lp

# Create a project and attach a recording
p = lp.proj(verbose=False)
rec = p.inst("my_subject")
rec.attach_edf("/path/to/recording.edf")
rec.attach_annot("/path/to/recording.annot")

# List available channels
print(rec.chs())

# Run a Luna command and retrieve results as a DataFrame
rec.eval("PSD sig=EEG dB spectrum")
df = rec.table("PSD", "CH_F")
print(df.head())
```

### Cohort workflow

```python
import lunapi as lp

p = lp.proj(verbose=False)
p.sample_list("study.lst")        # three-column file: ID, EDF path, annot path

# Run PSD across all recordings (returns dict of DataFrames)
results = p.proc("PSD sig=EEG dB spectrum")
df = results["PSD"]["CH_F"]
print(df.groupby("CH")["PSD"].mean())
```

### Python destrat command

The package also installs `destrat.py`, a reader for Luna result databases
in either format (SQLite or typed DuckDB, detected from the file). It accepts
the common native `destrat` query options, including row and column
stratifiers and level restrictions:

```bash
destrat.py out.db
destrat.py out.db +PSD -r CH F -v PSD
destrat.py out.db +PSD -r F/11,15 CH -c B -v PSD
destrat.py out.db +PSD -r CH -c B -v PSD --parquet psd.parquet
```

Multiple databases (mixed formats) and glob patterns are accepted.  Extracted
tables are written as tab-delimited output to standard output, or to Parquet
with `--parquet`.  The same reader is available from Python as
`lp.destrat(...)`, with `.get()` returning typed DataFrames and
`.to_parquet()` writing Parquet natively.

### Result databases (lunapi 1.9)

Persisted output from the Python API is now a typed DuckDB database by
default; SQLite stays fully supported with `format="sqlite"`, and existing
SQLite files are read as before. `luna.py -o` still writes SQLite (`-d`
writes DuckDB). In-memory `proc()` never creates files.

```python
with p.output("results.db"):          # or p.output("results.db", format="sqlite")
    for i in range(1, p.nobs() + 1):
        p.inst(i).edf.eval_file("PSD sig=EEG spectrum")
res = p.proc_parallel("PSD sig=EEG", workers=4, out_db="results")   # results-N.db (DuckDB)
lp.destrat(res.out_paths).get("PSD", r="CH F", v="PSD")
lp.capabilities()                         # what this build supports

p.import_db("results.db")             # lazy: reads the catalog only
p.table("PSD", "CH_F")                    # reads this one table
```

`import_db` no longer loads the whole file: each `table()` reads one table,
and one above `lunapi.resultdb.LOAD_LIMIT` values raises `ResultSizeError`
(with alternatives) unless `force=True`.

See [docs/RESULTS.md](docs/RESULTS.md) for format rules, type handling,
failure behaviour, Parquet export and the 1.9 changes.

### Automated sleep staging

```python
rec.eval("RUN-POPS sig=C3 ref=M2 path=~/dropbox/pops")   # point to downloaded POPS models
stages = rec.table("RUN_POPS", "E")   # per-epoch predictions
print(stages["PRED"].value_counts())
```

Full documentation, command reference, and interactive notebooks are at [zzz.nyspi.org/luna/](https://zzz.nyspi.org/luna/).

---

## Native macOS builds

ONNX Runtime (ORT) support is disabled by default. The build skips ORT
compilation, linking, and wheel bundling; ORT-dependent commands are unavailable.
After switching from an ORT-enabled cache, rebuild Luna once:

```bash
NATIVE_DEPS_MODE=luna bash build-macos.sh
pip install .
```

To enable ORT, use `LUNAPI_ORT=1` for both the native build and `pip install`.
Use `NATIVE_DEPS_MODE=all` to build ORT if it is not already cached.

## Native builds: luna-base pin and DuckDB

`build-macos.sh` and `build-linux.sh` build libluna from a pinned luna-base
commit and with DuckDB result support:

* `LUNA_BASE_REF` — branch, tag or commit (default `luna-1.9-dev`), resolved
  once to a commit; recorded in `depends/libluna-revision` and reported by
  `lp.capabilities()["luna_base_revision"]`. A cached libluna is reused only
  for the same commit and DuckDB setting.
* The static DuckDB SDK is built once with luna-base's
  `scripts/ci/build_duckdb.py` (CMake required) and staged in
  `depends/duckdb`; Windows uses an MSVC `/MD` SDK
  (`build_duckdb.py --toolchain msvc`).
* `LUNAPI_DUCKDB=0` gives an SQLite-only developer build, for both the native
  build and `pip install`; writes then need `format="sqlite"`.
* For a local SDK, `LUNAPI_DUCKDB_DIR=/path/to/duckdb-sdk pip install .`.

## Testing

```bash
pip install -e ".[dev]"
pytest
```

The suite covers the core workflow (load instance, run commands, retrieve tables, extract signals, annotation handling, sample-list workflow), result databases in both formats (typed round trips, destrat queries, Parquet, failure handling, parallel output, CLI options), visualization helpers, GPA utilities, and package smoke tests. No real EDF files are required — a synthetic recording is generated by the test fixtures. Install `.[test]` for the optional `pyarrow` Parquet readback and Python `duckdb` coexistence tests.

---

## Documentation

| Resource | URL |
|---|---|
| Luna ecosystem | https://zzz.nyspi.org/luna/ |
| lunapi notebooks | https://github.com/remnrem/luna-api/tree/main/notebooks |
| Lunascope desktop app | https://github.com/Lorcan7274/lunascope |
| NSRR | https://sleepdata.org |


---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines on bug reports, feature requests, and pull requests.

## Questions / Support

Open an issue on GitHub or write to `luna.remnrem@gmail.com`.
