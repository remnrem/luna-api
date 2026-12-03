
//    --------------------------------------------------------------------
//
//    This file is part of Luna.
//
//    LUNA is free software: you can redistribute it and/or modify
//    it under the terms of the GNU General Public License as published by
//    the Free Software Foundation, either version 3 of the License, or
//    (at your option) any later version.
//
//    Luna is distributed in the hope that it will be useful,
//    but WITHOUT ANY WARRANTY; without even the implied warranty of
//    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
//    GNU General Public License for more details.
//
//    You should have received a copy of the GNU General Public License
//    along with Luna. If not, see <http://www.gnu.org/licenses/>.
//
//    Please see LICENSE.txt for more details.
//
//    --------------------------------------------------------------------

#include <pybind11/eigen.h>
#include <pybind11/numpy.h>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include "luna.h"
#include "lunapi/result_query.h"
#include "duckdb/malloc_arena.h"

#include <climits>
#include <cmath>
#include <set>

#ifndef LUNAPI_LUNA_BASE_REVISION
#define LUNAPI_LUNA_BASE_REVISION ""
#endif

namespace py = pybind11;

using namespace pybind11::literals;

namespace {

// ---------------------------------------------------------------------------
// Python -> native result values. One validated conversion is shared by
// inject_table() and write_db(), so booleans, signed 64-bit integers and
// missing values are handled identically on every path.
//
//   None, float NaN, pandas.NA/NaT, NumPy NaN/NaT     -> missing (monostate)
//   bool / numpy.bool_   (tested before int)          -> bool
//   int / NumPy integer  (exact, signed 64-bit range) -> int, or int64 if large
//   float / NumPy float                               -> double
//   str                                               -> string, verbatim
//
// Integers are never routed through double; out-of-range values raise
// OverflowError rather than wrapping. Other objects (dates, Decimal, bytes,
// ...) raise TypeError instead of being stringified.

bool missing_sentinel(const py::handle &v)
{
  const std::string type = py::str(py::type::handle_of(v).attr("__name__"));
  return type == "NAType" || type == "NaTType";
}

rtable_elem_t to_rtable_elem(py::handle v, const std::string &column)
{
  if (v.is_none()) return std::monostate{};
  if (py::isinstance<py::bool_>(v)) return v.cast<bool>();
  if (py::isinstance<py::int_>(v)) {
    int overflow = 0;
    const long long x = PyLong_AsLongLongAndOverflow(v.ptr(), &overflow);
    if (overflow != 0)
      throw py::value_error("integer in column '" + column + "' is outside the signed 64-bit range");
    if (x == -1 && PyErr_Occurred()) throw py::error_already_set();
    if (x >= INT_MIN && x <= INT_MAX) return int(x);
    return int64_t(x);
  }
  if (py::isinstance<py::float_>(v)) {
    const double d = v.cast<double>();
    if (std::isnan(d)) return std::monostate{};
    return d;
  }
  if (py::isinstance<py::str>(v)) return v.cast<std::string>();
  if (missing_sentinel(v)) return std::monostate{};
  // NumPy scalars: unwrap to the equivalent Python scalar (bool_ -> bool,
  // int64 -> int, float64 -> float, str_ -> str). datetime64 is rejected below.
  if (py::hasattr(v, "dtype") && py::hasattr(v, "item")) {
    const std::string kind = py::str(v.attr("dtype").attr("kind"));
    if (kind == "M" || kind == "m") {
      const bool nat = py::module_::import("numpy").attr("isnat")(v).cast<bool>();
      if (nat) return std::monostate{};
    } else if (kind == "b" || kind == "i" || kind == "u" || kind == "f" || kind == "U") {
      if (kind == "u") {
        py::object item = v.attr("item")();
        int overflow = 0;
        PyLong_AsLongLongAndOverflow(item.ptr(), &overflow);
        if (overflow != 0)
          throw py::value_error("integer in column '" + column + "' is outside the signed 64-bit range");
        return to_rtable_elem(item, column);
      }
      return to_rtable_elem(v.attr("item")(), column);
    }
  }
  throw py::type_error("unsupported value of type " +
                       std::string(py::str(py::type::handle_of(v).attr("__name__"))) +
                       " in result column '" + column +
                       "'; use None, bool, int, float or str (convert dates/times to text explicitly)");
}

bool is_text_like(const py::handle &h)
{
  return py::isinstance<py::str>(h) || py::isinstance<py::bytes>(h);
}

// Column-major table from names plus one sequence per column. Shapes are
// validated before any value is accessed.
rtable_data_t to_rtable_data(const std::vector<std::string> &cols, const py::handle &data_cols,
                             const std::string &what)
{
  std::set<std::string> names;
  for (const auto &c : cols) {
    if (c.empty()) throw py::value_error(what + ": empty column name");
    if (!names.insert(c).second) throw py::value_error(what + ": duplicate column name '" + c + "'");
  }
  if (is_text_like(data_cols) || !py::isinstance<py::sequence>(data_cols))
    throw py::type_error(what + ": data must be a sequence of columns");
  const py::sequence columns = py::reinterpret_borrow<py::sequence>(data_cols);
  if (columns.size() != cols.size())
    throw py::value_error(what + ": " + std::to_string(cols.size()) + " column names but " +
                          std::to_string(columns.size()) + " data columns");
  rtable_data_t data;
  data.reserve(cols.size());
  size_t nrows = 0;
  for (size_t j = 0; j < cols.size(); ++j) {
    py::object col = columns[j];
    if (is_text_like(col) || !py::isinstance<py::sequence>(col)) {
      // accept other iterables (e.g. NumPy arrays) by materializing a list
      if (is_text_like(col) || !py::hasattr(col, "__iter__"))
        throw py::type_error(what + ": column '" + cols[j] + "' must be a sequence of values");
      col = py::list(col);
    }
    const py::sequence values = py::reinterpret_borrow<py::sequence>(col);
    if (j == 0) nrows = values.size();
    else if (values.size() != nrows)
      throw py::value_error(what + ": column '" + cols[j] + "' has " + std::to_string(values.size()) +
                            " values; expected " + std::to_string(nrows));
    std::vector<rtable_elem_t> out;
    out.reserve(nrows);
    for (size_t i = 0; i < nrows; ++i) out.push_back(to_rtable_elem(values[i], cols[j]));
    data.push_back(std::move(out));
  }
  return data;
}

rtable_t to_rtable(const std::vector<std::string> &cols, const py::handle &data_cols, const std::string &what)
{
  rtable_t t;
  t.cols = cols;
  t.data = to_rtable_data(cols, data_cols, what);
  t.nrows = t.data.empty() ? 0 : int(t.data[0].size());
  return t;
}

rtables_return_t to_rtables(const py::dict &input)
{
  rtables_return_t tables;
  for (auto item : input) {
    const std::string cmd = py::str(item.first);
    if (!py::isinstance<py::dict>(item.second))
      throw py::type_error("write_db: tables['" + cmd + "'] must be a dict of strata -> (columns, data)");
    for (auto table_item : item.second.cast<py::dict>()) {
      const std::string strata = py::str(table_item.first);
      const std::string what = "write_db table " + cmd + "/" + strata;
      py::handle spec = table_item.second;
      if (!py::isinstance<py::sequence>(spec) || is_text_like(spec) || py::len(spec) != 2)
        throw py::type_error(what + ": expected a (columns, data) pair");
      const py::sequence pair = py::reinterpret_borrow<py::sequence>(spec);
      const auto cols = pair[0].cast<std::vector<std::string>>();
      tables[cmd][strata] = std::make_tuple(cols, to_rtable_data(cols, pair[1], what));
    }
  }
  return tables;
}

std::set<std::string> string_set(const py::handle &h, const char *what)
{
  std::set<std::string> out;
  if (h.is_none()) return out;
  if (py::isinstance<py::str>(h)) { out.insert(h.cast<std::string>()); return out; }
  for (auto x : h) {
    if (!py::isinstance<py::str>(x)) throw py::type_error(std::string(what) + " must contain strings");
    out.insert(x.cast<std::string>());
  }
  return out;
}

std::vector<std::string> string_list(const py::handle &h, const char *what)
{
  std::vector<std::string> out;
  if (h.is_none()) return out;
  if (py::isinstance<py::str>(h)) { out.push_back(h.cast<std::string>()); return out; }
  for (auto x : h) {
    if (!py::isinstance<py::str>(x)) throw py::type_error(std::string(what) + " must contain strings");
    out.push_back(x.cast<std::string>());
  }
  return out;
}

// Structured query from keyword arguments. None means "all" for variables and
// ids; an explicitly empty list selects nothing.
luna_results::query_t make_query(const py::handle &paths, const std::string &command,
                                 const py::handle &rows, const py::handle &cols,
                                 const py::handle &levels, const py::handle &variables,
                                 const py::handle &ids)
{
  luna_results::query_t q;
  q.paths = string_list(paths, "paths");
  q.command = command;
  q.row_factors = string_list(rows, "row factors");
  q.col_factors = string_list(cols, "column factors");
  if (!levels.is_none())
    for (auto item : levels.cast<py::dict>())
      q.levels[py::str(item.first)] = string_set(item.second, "factor levels");
  q.all_variables = variables.is_none();
  q.variables = string_list(variables, "variables");
  q.all_ids = ids.is_none();
  q.ids = string_set(ids, "ids");
  return q;
}

py::dict file_info_dict(const luna_results::file_info_t &f)
{
  py::list tables, variables;
  for (const auto &t : f.tables)
    tables.append(py::dict("command"_a = t.command, "factors"_a = t.factors, "variables"_a = t.variables,
                           "levels"_a = t.levels, "timepoints"_a = t.timepoints));
  for (const auto &v : f.variables)
    variables.append(py::dict("command"_a = v.command, "variable"_a = v.variable, "label"_a = v.label));
  return py::dict("path"_a = f.path, "format"_a = f.format, "ids"_a = f.ids, "commands"_a = f.commands,
                  "tables"_a = tables, "variables"_a = variables);
}

// Typed columns -> [(name, kind, values, missing, levels)] without per-value
// Python objects for numeric columns: vectors are moved into NumPy arrays.
// kind: 'i' int64, 'f' float64, 'b' bool, 's' text (int32 codes into levels,
// -1 = missing), 'o' mixed (a list of Python values). missing: a bool array
// for 'i'/'b' when any value is missing, else None.
template <class T>
py::array vector_array(std::vector<T> &&v, const char *dtype = nullptr)
{
  auto *p = new std::vector<T>(std::move(v));
  py::capsule owner(p, [](void *x) { delete static_cast<std::vector<T> *>(x); });
  const py::dtype dt = dtype ? py::dtype(dtype) : py::dtype::of<T>();
  return py::array(dt, {py::ssize_t(p->size())}, {py::ssize_t(sizeof(T))}, p->data(), owner);
}

py::object element_object(const rtable_elem_t &x)
{
  if (const auto p = std::get_if<std::string>(&x)) return py::str(*p);
  if (const auto p = std::get_if<double>(&x)) return py::float_(*p);
  if (const auto p = std::get_if<int>(&x)) return py::int_(*p);
  if (const auto p = std::get_if<int64_t>(&x)) return py::int_(*p);
  if (const auto p = std::get_if<bool>(&x)) return py::bool_(*p);
  return py::none();
}

py::list columns_object(luna_results::columns_t &&t)
{
  py::list out;
  for (auto &c : t.columns) {
    py::object values, missing = py::none(), levels = py::none();
    switch (c.kind) {
    case luna_results::column_t::integer: values = vector_array(std::move(c.ints)); break;
    case luna_results::column_t::real: values = vector_array(std::move(c.reals)); break;
    case luna_results::column_t::boolean: values = vector_array(std::move(c.bools), "bool"); break;
    case luna_results::column_t::text:
      values = vector_array(std::move(c.codes));
      levels = py::cast(c.levels);
      break;
    default: {
      py::list l(c.cells.size());
      for (size_t i = 0; i < c.cells.size(); ++i) l[i] = element_object(c.cells[i]);
      values = l;
    }
    }
    if (!c.missing.empty()) missing = vector_array(std::move(c.missing), "bool");
    out.append(py::make_tuple(c.name, std::string(1, char(c.kind)), values, missing, levels));
  }
  return out;
}

} // namespace

PYBIND11_MODULE(lunapi0, m) {

  // On hosts with a ulimit -v cap, keep glibc malloc arenas few enough that
  // DuckDB's threads fit (no-op otherwise, or if MALLOC_ARENA_MAX is set).
  luna_limit_malloc_arenas();

  m.doc() = "LunaAPI: Python bindings for the Luna C/C++ library";
  // NOTE:
  // - This module intentionally exposes a thin binding layer.
  // - Higher-level ergonomics, dataframe conversion, and plotting live in
  //   the Python wrappers under src/lunapi/*.py.

  m.def("inaugurate", &lunapi_t::inaugurate, py::return_value_policy::reference,
        "Start/return a reference to the Luna engine");

  m.def("retire", &lunapi_t::retire, "Retire an extant Luna engine");

  m.def("cmdfile", &lunapi_t::cmdfile, "Load a Luna script from a file");

  m.def("version", &lunapi_t::version, "Version of Luna");

  m.def("fetch_doms", &lunapi_t::fetch_doms, "Fetch all command domains");
  m.def("fetch_cmds", &lunapi_t::fetch_cmds, "Fetch all commands");
  m.def("fetch_params", &lunapi_t::fetch_params,
        "Fetch all parameters for a command");
  m.def("fetch_tbls", &lunapi_t::fetch_tbls, "Fetch all tables for a command");
  m.def("fetch_vars", &lunapi_t::fetch_vars,
        "Fetch all variables for a command/table");

  m.def("fetch_desc_dom", &lunapi_t::fetch_desc_dom,
        "Description for a domain");
  m.def("fetch_desc_cmd", &lunapi_t::fetch_desc_cmd,
        "Description for a command");
  m.def("fetch_desc_param", &lunapi_t::fetch_desc_param,
        "Description for a command/parameter");
  m.def("fetch_desc_tbl", &lunapi_t::fetch_desc_tbl,
        "Description for a command/table");
  m.def("fetch_desc_var", &lunapi_t::fetch_desc_var,
        "Description for a command/table/variable");

  //
  // Result-database capabilities, format detection and the structured
  // query/export bridge (independent of the computation engine's writer
  // and result cache).
  //

  m.def("has_duckdb", &lunapi_t::has_duckdb,
        "True if this build can write/read typed DuckDB result databases and Parquet");
  m.def("duckdb_version", &lunapi_t::duckdb_version,
        "Embedded DuckDB engine version, or an empty string if not compiled in");
  m.attr("luna_base_revision") = std::string(LUNAPI_LUNA_BASE_REVISION);

  m.def("result_format", &luna_results::detect_format, py::arg("path"),
        "Detect a result database format from its header: 'sqlite', 'duckdb', 'absent' or 'unknown'");
  m.def("result_can_read", &luna_results::can_read, py::arg("format"),
        "True if this build can read result databases of the given format");

  m.def(
      "result_inspect",
      [](const std::string &path, bool tables) {
        luna_results::file_info_t info;
        {
          py::gil_scoped_release r;
          info = luna_results::inspect(path, tables);
        }
        return file_info_dict(info);
      },
      py::arg("path"), py::arg("tables") = true,
      "Logical metadata (ids, commands, command/factor tables and variables) for one result database");

  m.def(
      "result_query",
      [](py::object paths, const std::string &command, py::object rows, py::object cols,
         py::object levels, py::object variables, py::object ids) {
        const auto q = make_query(paths, command, rows, cols, levels, variables, ids);
        luna_results::table_t t;
        {
          py::gil_scoped_release r;
          t = luna_results::query(q);
        }
        return py::make_tuple(t.columns, t.types, t.data, t.matched_files);
      },
      py::arg("paths"), py::arg("command") = "", py::arg("rows") = py::none(),
      py::arg("cols") = py::none(), py::arg("levels") = py::none(),
      py::arg("variables") = py::none(), py::arg("ids") = py::none(),
      "Extract one logical wide table (ID, row factors, VAR[.F_L] columns) from one or more "
      "SQLite/DuckDB result databases. Returns (columns, types, column-major data, matched_files). "
      "variables/ids: None selects all, an empty list selects none.");

  m.def(
      "result_export_parquet",
      [](py::object paths, const std::string &output, const std::string &command, py::object rows,
         py::object cols, py::object levels, py::object variables, py::object ids) {
        const auto q = make_query(paths, command, rows, cols, levels, variables, ids);
        py::gil_scoped_release r;
        luna_results::export_parquet(q, output);
      },
      py::arg("paths"), py::arg("output"), py::arg("command") = "", py::arg("rows") = py::none(),
      py::arg("cols") = py::none(), py::arg("levels") = py::none(),
      py::arg("variables") = py::none(), py::arg("ids") = py::none(),
      "Write the result_query() table to a typed Parquet file (requires DuckDB support)");

  m.def(
      "result_tables",
      [](const std::string &path, py::object ids) {
        const bool all = ids.is_none();
        const auto sel = string_set(ids, "ids");
        luna_results::stored_catalog_t c;
        {
          py::gil_scoped_release r;
          c = luna_results::stored_tables(path, all, sel);
        }
        py::list tables;
        for (const auto &t : c.tables)
          tables.append(py::make_tuple(t.command, t.strata, t.factors, t.variables, t.rows, t.values));
        return py::dict("format"_a = c.format, "ids"_a = c.ids, "tables"_a = tables);
      },
      py::arg("path"), py::arg("ids") = py::none(),
      "Stored tables, as import_db() would key them, with sizes: {format, ids, tables: "
      "[(command, strata, factors, variables, rows, values)]}. ids: None = all, empty = nobody");

  m.def(
      "result_table",
      [](const std::string &path, const std::string &command, const std::string &strata, py::object ids, bool sort) {
        const bool all = ids.is_none();
        const auto sel = string_set(ids, "ids");
        luna_results::columns_t t;
        {
          py::gil_scoped_release r;
          t = luna_results::read_table(path, command, strata, all, sel, sort);
        }
        return columns_object(std::move(t));
      },
      py::arg("path"), py::arg("command"), py::arg("strata"), py::arg("ids") = py::none(),
      py::arg("sort") = false,
      "One stored table as typed columns [(name, kind, values, missing, levels)]; rows as stored, "
      "or with sort=True by ID then factors");

  py::class_<waveform_block_t>(m, "waveform_block")
      .def(py::init<>())
      .def_readwrite("label", &waveform_block_t::label)
      .def_readwrite("unit", &waveform_block_t::unit)
      .def_readwrite("sr", &waveform_block_t::sr)
      .def_readwrite("sample_step_tp", &waveform_block_t::sample_step_tp)
      .def_readwrite("data_start_sec", &waveform_block_t::data_start_sec)
      .def_readwrite("data_stop_sec", &waveform_block_t::data_stop_sec)
      .def_readwrite("rel_time", &waveform_block_t::rel_time)
      .def_readwrite("values", &waveform_block_t::values)
      .def_readwrite("feature_qc", &waveform_block_t::feature_qc)
      .def_readwrite("features", &waveform_block_t::features);

  py::class_<waveform_event_t>(m, "waveform_event")
      .def(py::init<>())
      .def_readwrite("annot", &waveform_event_t::annot)
      .def_readwrite("instance", &waveform_event_t::instance)
      .def_readwrite("annot_ch", &waveform_event_t::annot_ch)
      .def_readwrite("meta", &waveform_event_t::meta)
      .def_readwrite("annot_start_sec", &waveform_event_t::annot_start_sec)
      .def_readwrite("annot_stop_sec", &waveform_event_t::annot_stop_sec)
      .def_readwrite("anchor_sec", &waveform_event_t::anchor_sec)
      .def_readwrite("wave_start_sec", &waveform_event_t::wave_start_sec)
      .def_readwrite("wave_stop_sec", &waveform_event_t::wave_stop_sec)
      .def_readwrite("blocks", &waveform_event_t::blocks);

  py::class_<waveform_extract_result_t>(m, "waveform_extract_result")
      .def(py::init<>())
      .def_readwrite("requested_annots", &waveform_extract_result_t::requested_annots)
      .def_readwrite("requested_channels", &waveform_extract_result_t::requested_channels)
      .def_readwrite("feature_names", &waveform_extract_result_t::feature_names)
      .def_readwrite("events", &waveform_extract_result_t::events)
      .def_readwrite("dropped", &waveform_extract_result_t::dropped)
      .def_readwrite("align", &waveform_extract_result_t::align)
      .def_readwrite("mode", &waveform_extract_result_t::mode)
      .def_readwrite("pre_secs", &waveform_extract_result_t::pre_secs)
      .def_readwrite("post_secs", &waveform_extract_result_t::post_secs)
      .def_readwrite("flank_left_secs", &waveform_extract_result_t::flank_left_secs)
      .def_readwrite("flank_right_secs", &waveform_extract_result_t::flank_right_secs)
      .def_readwrite("total_events", &waveform_extract_result_t::total_events);

  //
  // lunapi_t engine class
  //
  // Indexing semantics in this low-level binding are C++ native (0-based)
  // for sample-list position arguments. Higher-level Python wrappers may
  // choose to expose 1-based UX for end-users.

  py::class_<lunapi_t>(m, "luna")

      .def("read_hdstats_pc_model", &lunapi_t::read_hdstats_pc_model,
           py::arg("model_file"),
           "Read and validate an HDSTATS-PC model using Luna's native model reader; returns normalized JSON.")

      .def("read_hdstats_pc_descriptor", &lunapi_t::read_hdstats_pc_descriptor,
           py::arg("model_file"), py::arg("descriptor_file"),
           "Read and validate an HDSTATS-PC descriptor against its fitted model; returns normalized JSON with reviewed semantics and oriented loadings.")

      .def("read_sample_list", &lunapi_t::read_sample_list,
           "Load a sample list from a file")

      .def("build_sample_list", &lunapi_t::build_sample_list,
           "Load a sample list from a file")

      .def("set_sample_list", &lunapi_t::set_sample_list,
           "Set sample list directly")

      .def("get_sample_list", &lunapi_t::sample_list,
           "Return the loaded sample list")

      .def("validate_sample_list", &lunapi_t::validate_sample_list,
           "Validate an attached sample list")

      .def("insert_inst", &lunapi_t::insert_inst)

      .def("nobs", &lunapi_t::nobs)

      .def("clear", &lunapi_t::clear)

      .def("silence", &lunapi_t::silence)

      .def("is_silenced", &lunapi_t::is_silenced)

      .def("flush", &lunapi_t::flush)

      .def("reinit", &lunapi_t::re_init)

      .def("reset", &lunapi_t::reset)

      .def("include", &lunapi_t::includefile, "Include a @parameter-file")

      .def("aliases", &lunapi_t::aliases,
           "Return table of signal & annotation aliases/mappings")

      .def("opt",
           py::overload_cast<const std::string &, const std::string &>(
               &lunapi_t::var),
           "Set an option value")

      .def("get_opt",
           py::overload_cast<const std::string &>(&lunapi_t::var, py::const_),
           "Show an option value")

      .def("get_opts",
           py::overload_cast<const std::vector<std::string> &>(&lunapi_t::vars,
                                                               py::const_),
           "Show multiple option values")

      .def("get_all_opts", py::overload_cast<>(&lunapi_t::vars, py::const_),
           "Show all option values")

      .def("clear_opts", &lunapi_t::dropvars, "Clear options")

      .def("clear_all_opts", &lunapi_t::dropallvars, "Clear all options")

      .def("clear_ivars", &lunapi_t::clear_ivars,
           "Clear all individual-variables")

      .def(
          "inst", py::overload_cast<int>(&lunapi_t::inst, py::const_),
          "Return a lunapi-instance object from a sample list by 0-based index")

      .def("inst",
           py::overload_cast<const std::string &>(&lunapi_t::inst, py::const_),
           "Generate an lunapi-instance")

      .def("empty_inst",
           py::overload_cast<const std::string &, const int, const int,
                             const std::string &, const std::string &>(
               &lunapi_t::inst, py::const_),
           "Generate an empty lunapi-instance of fixed record size")

      .def("inst",
           py::overload_cast<const std::string &, const std::string &>(
               &lunapi_t::inst, py::const_),
           "Generate an lunapi-instance with attached EDF")

      .def("inst",
           py::overload_cast<const std::string &, const std::string &,
                             const std::string &>(&lunapi_t::inst, py::const_),
           "Generate an lunapi-instance with attached EDF & annotation")

      .def("inst",
           py::overload_cast<const std::string &, const std::string &,
                             const std::set<std::string> &>(&lunapi_t::inst,
                                                            py::const_),
           "Generate an lunapi-instance with attached EDF & annotations")

      .def("get_n", &lunapi_t::get_n)
      // get_n/get_id are optional-valued in C++; missing values map to None.
      .def("get_id", &lunapi_t::get_id)

      .def("get_edf", &lunapi_t::get_edf)

      .def("get_annot", &lunapi_t::get_annot)

      // Raw native imports (SQLite or typed DuckDB, detected from the header).
      // A nonexistent path returns [] and leaves the result cache unchanged;
      // an empty ID set means all IDs. The Python wrappers reject missing
      // paths and handle empty selections before calling these.
      .def("import_db",
           py::overload_cast<const std::string &>(&lunapi_t::import_db),
           py::arg("path"),
           "Import a result database (format detected from its header) into the result cache")

      .def(
          "import_db_subset",
          py::overload_cast<const std::string &, const std::set<std::string> &>(
              &lunapi_t::import_db),
          py::arg("path"), py::arg("ids"),
          "Import selected IDs from a result database (an empty set imports all IDs)")

      .def("desc", &lunapi_t::desc,
           "Table of basic descripives for all individuals")

      .def("eval", &lunapi_t::eval,
           "Evaluate a Luna command sequence given an attached EDF")

      .def("commands", &lunapi_t::commands,
           "List commands resulting from a prior eval()")

      .def("strata", &lunapi_t::strata,
           "List command/strata tuples resulting from a prior eval()")

      .def("vars", &lunapi_t::variables,
           "List variables (columns) from a table (defined by a command/strat "
           "pair) from a prior eval()")

      .def("table",
           py::overload_cast<const std::string &, const std::string &>(
               &lunapi_t::results, py::const_),
           "Return a result table (defined by a command/strata pair) from a "
           "prior eval()")

      .def("table_columns",
           [](const lunapi_t &self, const std::string &cmd, const std::string &strata) {
             auto r = self.results(cmd, strata);
             return columns_object(luna_results::to_columns(std::get<0>(r), std::move(std::get<1>(r))));
           },
           py::arg("cmd"), py::arg("strata"),
           "A result-cache table as typed columns [(name, kind, values, missing, levels)]")

      .def("tables", py::overload_cast<>(&lunapi_t::results, py::const_),
           "Return a result table (defined by a command/strata pair) from a "
           "prior eval()")

      .def("inject_table",
           [](lunapi_t & self,
              const std::string & cmd,
              const std::string & strata,
              const std::vector<std::string> & col_names,
              py::object data_cols) {
             self.inject_table(cmd, strata,
                               to_rtable(col_names, data_cols, "inject_table " + cmd + "/" + strata));
           },
           py::arg("cmd"), py::arg("strata"), py::arg("columns"), py::arg("data"),
           "Inject a result table directly into the result store")

      .def("output_attach",    &lunapi_t::output_attach_format,
           py::arg("path"), py::arg("format") = "duckdb",
           "Attach a result output database, replacing any existing file. "
           "format is 'duckdb' (the 1.9 default) or 'sqlite'; it is validated "
           "before the destination is touched. Append is not supported.")

      .def("output_plaintext", &lunapi_t::output_plaintext,
           "Set plain-text table output root folder")

      .def("output_close",     &lunapi_t::output_close,
           "Close and flush the current file output")

      .def("write_db",
           [](lunapi_t & self, const std::string & path,
              const std::string & id, const std::string & file,
              py::dict input, const std::string & format) {
             const rtables_return_t tables = to_rtables(input);
             self.write_db_format(path, id, file, tables, format);
           },
           py::arg("path"), py::arg("id"), py::arg("file"), py::arg("tables"),
           py::arg("format") = "duckdb",
           "Write {cmd: {strata: (columns, data)}} result tables to a new database "
           "(format 'duckdb' or 'sqlite'), replacing any existing file")

      .def("export_parquet",
           [](lunapi_t & self, const std::string & database, const std::string & output,
              const std::string & command, const std::string & strata,
              py::object variables, py::object ids, bool sort) {
             const auto v = string_set(variables, "variables");
             const auto i = string_set(ids, "ids");
             py::gil_scoped_release r;
             self.export_parquet(database, output, command, strata, v, i, sort);
           },
           py::arg("database"), py::arg("output"), py::arg("command"), py::arg("strata"),
           py::arg("variables") = py::none(), py::arg("ids") = py::none(),
           py::arg("sort") = false,
           "Export one exact command/factor table to Parquet (empty variables/ids mean all; "
           "rows in stored order unless sort)")

      .def("run_gpa",
           &lunapi_t::run_gpa,
           "Run --gpa-prep (prep_mode=True) or --gpa (prep_mode=False) without "
           "an EDF context.  opts is a dict[str,str] of Luna parameter names to "
           "values; use empty string for flag-only params (e.g. {'manifest':''}).  "
           "Returns (rtables_return_t, stdout_str) where stdout_str contains any "
           "tab-delimited manifest/dump text written by the GPA internals.")

      .def("gpa_has_cache",
           &lunapi_t::gpa_has_cache,
           "True if a GPA analysis matrix is cached from the most recent gpa_run().")

      .def("gpa_clear_cache",
           &lunapi_t::gpa_clear_cache,
           "Release the cached GPA matrix to free memory.")

      .def("gpa_get_xy",
           &lunapi_t::gpa_get_xy,
           "Return (ids, x_vals, y_vals) from the cached GPA matrix for the given "
           "pair of variable names, excluding rows where either value is NaN.")

      .def("gpa_get_xy_partial",
           &lunapi_t::gpa_get_xy_partial,
           "Return (ids, x_resid, y_resid) from the cached GPA matrix after "
           "projecting out the Z covariates (plus intercept) from both X and Y. "
           "Excludes rows where X, Y, or any Z is NaN.");

  //
  // lunapi_inst_t : individual instance (EDF/annotation pair)
  //

  py::class_<lunapi_inst_t, std::shared_ptr<lunapi_inst_t>>(m, "inst")

      // .def(py::init<const std::string &>(),
      // 	 py::arg( "id" ) = "id1" )

      .def("attach_edf", &lunapi_inst_t::attach_edf, py::arg("filename"),
           py::arg("annots") = std::set<std::string>{}, "Attach an EDF")

      .def("attach_annot", &lunapi_inst_t::attach_annot,
           "Attach an annotation file to the current EDF", "annotfile"_a)

      .def("refresh", &lunapi_inst_t::refresh, "Reattach the current EDF")

      .def("refresh_channel_vars", &lunapi_inst_t::refresh_channel_vars, "Re-populate channel-type variables (e.g. ${eeg}) without re-reading from disk")

      .def("drop", &lunapi_inst_t::drop, "Drop the current EDF")

      .def("desc", &lunapi_inst_t::desc, "Return basic descriptive information")

      .def("channels", &lunapi_inst_t::channels,
           "Return a list of channel labels")

      .def("chs", &lunapi_inst_t::channels, "Return a list of channel labels")

      .def("has_channels", &lunapi_inst_t::has_channels,
           "Return boolean for whether channels exist (with aliasing)")

      .def("has", &lunapi_inst_t::has_channels,
           "Return boolean for whether channels exist (with aliasing)")

      .def("annots", &lunapi_inst_t::annots,
           "Return a list of all annotations class labels")

      .def("fetch_annots", &lunapi_inst_t::fetch_annots,
           "Return a list of intervals for selected annotations")

      .def("fetch_full_annots", &lunapi_inst_t::fetch_full_annots,
           py::arg("anns"), py::arg("add_keys") = false,
           "Return a list of intervals and meta-data for selected annotations")

      .def(
          "extract_event_waveforms",
          [](const lunapi_inst_t &self, const std::vector<std::string> &annots,
             const std::vector<std::string> &chs, double pre_secs,
             double post_secs, const std::string &align,
             const std::string &require) {
            py::gil_scoped_release r;
            return self.extract_event_waveforms(
                annots, chs, pre_secs, post_secs, align, require);
          },
          py::arg("annots"), py::arg("chs"), py::arg("pre_secs"),
          py::arg("post_secs"), py::arg("align") = "mid",
          py::arg("require") = "full",
          "Extract fixed event-locked waveform windows without holding the GIL")

      .def(
          "compute_waveform_features",
          [](const lunapi_inst_t &self, const waveform_extract_result_t &input,
             bool catch24, bool basic_stats) {
            py::gil_scoped_release r;
            return self.compute_waveform_features(input, catch24, basic_stats);
          },
          py::arg("input"), py::arg("catch24") = false,
          py::arg("basic_stats") = true,
          "Compute waveform features without holding the GIL")

      .def(
          "extract_event_waveforms_with_features",
          [](const lunapi_inst_t &self, const std::vector<std::string> &annots,
             const std::vector<std::string> &chs, double pre_secs,
             double post_secs, const std::string &align,
             const std::string &require, bool catch24, bool basic_stats) {
            py::gil_scoped_release r;
            return self.extract_event_waveforms_with_features(
                annots, chs, pre_secs, post_secs, align, require, catch24,
                basic_stats);
          },
          py::arg("annots"), py::arg("chs"), py::arg("pre_secs"),
          py::arg("post_secs"), py::arg("align") = "mid",
          py::arg("require") = "full", py::arg("catch24") = false,
          py::arg("basic_stats") = true,
          "Extract waveform windows and compute features without holding the GIL")

      .def("has_annots", &lunapi_inst_t::has_annots,
           "Return boolean for whether annotations exist (with aliasing)")

      .def("has_staging", &lunapi_inst_t::has_staging,
           "Return boolean for whether valid staging annotations exist")

      .def("stat", &lunapi_inst_t::status,
           "Return a dict of key details on the current EDF")

      .def("e2i", &lunapi_inst_t::epochs2intervals,
           "Convert epoch numbers to interval tuples", "e"_a)

      .def("s2i", &lunapi_inst_t::seconds2intervals,
           "Convert second (start/stop tuples) to interval tuples", "s"_a)

      .def("data", &lunapi_inst_t::data,
           "Return an array of one or more channels for all records", "chs"_a,
           "annots"_a, "time"_a = false)

      .def("slice", &lunapi_inst_t::slice,
           "Return a data matrix/column header tuple", "i"_a, "chs"_a,
           "annots"_a, "time"_a = false)

      .def("slices", &lunapi_inst_t::slices,
           "Return a list of data matrices (one per epoch/interval)", "i"_a,
           "chs"_a, "annots"_a, "time"_a = false)

      .def("insert_signal", &lunapi_inst_t::insert_signal, "Insert a signal",
           "label"_a, "data"_a, "sr"_a)

      .def("update_signal", &lunapi_inst_t::update_signal, "Update a signal",
           "label"_a, "data"_a)

      .def("insert_annot", &lunapi_inst_t::insert_annotation,
           "Insert an annotation", "label"_a, "intervals"_a,
           "durcol2"_a = false)

      .def("ivar",
           py::overload_cast<const std::string &, const std::string &>(
               &lunapi_inst_t::ivar),
           "Set an individual-variable")

      .def("get_ivar",
           py::overload_cast<const std::string &>(&lunapi_inst_t::ivar,
                                                  py::const_),
           "Return an individual-variable")

      .def("ivars", &lunapi_inst_t::ivars, "Return all individual-variables")

      .def("clear_ivar", &lunapi_inst_t::clear_ivar,
           "Clear individual-variables")

      .def("clear_selected_ivar", &lunapi_inst_t::clear_selected_ivar,
           "Clear selected individual-variables")

      .def("eval", &lunapi_inst_t::eval, "Evaluate Luna commands")

      .def(
          "eval_lunascope",
          [](lunapi_inst_t &self, const std::string &cmd) {
            // Release the GIL around long-running native eval; this keeps
            // other Python threads responsive while C++ executes.
            py::gil_scoped_release r;
            return self.eval(cmd); // long C++ work, no Python API
          },
          "Evaluate Luna commands without holding the GIL")

      .def(
          "eval_dummy", // debug code only
          [](lunapi_inst_t &self, const std::string &cmd) {
            // Same GIL policy as eval_lunascope().
            py::gil_scoped_release r;
            return self.eval_dummy(cmd);
          },
          "Evaluate Luna commands without holding the GIL")

      .def("proc", &lunapi_inst_t::eval_return_data,
           "Similar to eval(), but returns all data tables")

      .def(
          "proc_lunascope",
          [](lunapi_inst_t &self, const std::string &cmd) {
            // Return-data path can also be computationally heavy; release GIL.
            py::gil_scoped_release r;
            return self.eval_return_data(cmd); // long C++ work, no Python API
          },
          "Evaluate Luna commands without holding the GIL")

      .def("commands", &lunapi_inst_t::commands,
           "List commands resulting from a prior eval()")

      .def("strata", &lunapi_inst_t::strata,
           "List command/strata tuples resulting from a prior eval()")

      .def("vars", &lunapi_inst_t::variables,
           "List variables (columns) from a table (defined by a command/strat "
           "pair) from a prior eval()")

      .def("table",
           py::overload_cast<const std::string &, const std::string &>(
               &lunapi_inst_t::results, py::const_),
           "Return a result table (defined by a command/strata pair) from a "
           "prior eval()")

      .def("table_columns",
           [](const lunapi_inst_t &self, const std::string &cmd, const std::string &strata) {
             auto r = self.results(cmd, strata);
             return columns_object(luna_results::to_columns(std::get<0>(r), std::move(std::get<1>(r))));
           },
           py::arg("cmd"), py::arg("strata"),
           "A result table as typed columns [(name, kind, values, missing, levels)]")

      .def("tables", py::overload_cast<>(&lunapi_inst_t::results, py::const_),
           "Return a result table (defined by a command/strata pair) from a "
           "prior eval()")

      .def("inject_table",
           [](lunapi_inst_t & self,
              const std::string & cmd,
              const std::string & strata,
              const std::vector<std::string> & col_names,
              py::object data_cols) {
             self.rtables.tables[cmd][strata] =
                 to_rtable(col_names, data_cols, "inject_table " + cmd + "/" + strata);
           },
           py::arg("cmd"), py::arg("strata"), py::arg("columns"), py::arg("data"),
           "Inject a result table directly into the result store")

      .def(
          "eval_file",
          [](lunapi_inst_t &self, const std::string &cmd) {
            py::gil_scoped_release r;
            return self.eval_file(cmd);
          },
          "Evaluate Luna commands writing directly to the configured file output "
          "(no in-memory capture); caller must have called output_attach() or "
          "output_plaintext() on the project engine first. On failure the current "
          "subject is rolled back and file output is CLOSED (earlier subjects are "
          "kept); reattach explicitly before further file evaluation.")

      .def("get_id", [](const lunapi_inst_t &a) { return a.get_id(); })

      .def("__repr__", [](const lunapi_inst_t &a) {
        std::string s = "<lunapi-instance id:" + a.get_id();
        const std::string f1 = a.get_edf_file();
        const std::string f2 = a.get_annot_files();
        if (f1 != "")
          s += " edf:" + f1;
        if (f2 != "")
          s += " annot:" + f2;
        s += ">";
        return s;
      });

  //
  // annot_edit_t : single queued annotation edit
  //
  // Identity fields (aclass, inst_id, start_tp, stop_tp, ch_str) come
  // directly from fetch_all_annots_with_inst_ids() cols 0, 6, 4, 5, 7.
  // All action fields are optional; unset optionals remain None in Python.
  // del_ takes precedence over all other fields.
  // If new_start is set but new_stop is not, the interval is shifted
  // (duration preserved).

  py::class_<annot_edit_t>(m, "annot_edit")

      .def(py::init<>())

      // identity
      .def_readwrite("aclass",     &annot_edit_t::aclass)
      .def_readwrite("inst_id",    &annot_edit_t::inst_id)
      .def_readwrite("start_tp",   &annot_edit_t::start_tp)
      .def_readwrite("stop_tp",    &annot_edit_t::stop_tp)
      .def_readwrite("ch_str",     &annot_edit_t::ch_str)

      // actions  (del is a Python keyword, exposed as del_)
      .def_readwrite("del_",       &annot_edit_t::del)
      .def_readwrite("new_start",  &annot_edit_t::new_start)  // optional[int] or None
      .def_readwrite("new_stop",   &annot_edit_t::new_stop)   // optional[int] or None
      .def_readwrite("new_ch",      &annot_edit_t::new_ch)      // optional[str] or None
      .def_readwrite("new_inst_id", &annot_edit_t::new_inst_id) // optional[str] or None
      .def_readwrite("clear_meta",  &annot_edit_t::clear_meta)
      .def_readwrite("meta",       &annot_edit_t::meta);      // dict[str, str]

  //
  // segsrv_t : segment-server instance (linked to a single lunapi_inst_t)
  //
  // This class is intentionally exposed with low transformation overhead:
  // vectors/matrices are passed through as-is for notebook viewers.

  py::class_<segsrv_t>(m, "segsrv")

      .def(py::init<lunapi_inst_ptr>())

      .def("populate", &segsrv_t::populate,
           "Initiate segment-server channels, annots", "chs"_a, "anns"_a)

      .def(
          "populate_lunascope",
          [](segsrv_t &self, const std::vector<std::string> &chs,
             const std::vector<std::string> &anns) -> int {
            // populate() may read/decode substantial signal data.
            py::gil_scoped_release r;
            return self.populate(chs, anns);
          },
          "Initiate segment-server channels, annots", "chs"_a, "anns"_a)

      .def("set_window", &segsrv_t::set_window, "Define current window",
           "start"_a, "stop"_a)

      .def("set_pixel_width", &segsrv_t::set_pixel_width)

      .def("get_signal", &segsrv_t::get_signal)

      .def("get_timetrack", &segsrv_t::get_timetrack)

      .def("get_time_scale", &segsrv_t::get_time_scale)

      .def("set_scaling", &segsrv_t::set_scaling)

      .def("fix_physical_scale", &segsrv_t::fix_physical_scale)

      .def("empirical_physical_scale", &segsrv_t::empirical_physical_scale)

      .def("free_physical_scale", &segsrv_t::free_physical_scale)

      .def("get_scaled_signal", &segsrv_t::get_scaled_signal)

      .def("get_scaled_y", &segsrv_t::get_scaled_y)

      .def("get_gaps", &segsrv_t::get_gaps)

      .def("make_sigmod",
           &segsrv_t::sigmod_make_mod) // mod-lab, mod-ch, type, sos
      .def("apply_sigmod",
           &segsrv_t::sigmod_apply_mod) // mod-lab, target-ch, target-ch-slot
      .def("get_sigmod_timetrack",
           &segsrv_t::sigmod_get_timetrack) // bin (following apply_mod())

      .def("get_sigmod_scaled_signal",
           &segsrv_t::sigmod_get_scaled_signal) // bin (following apply_mod())

      .def("apply_filter", &segsrv_t::apply_filter)

      .def("clear_filter", &segsrv_t::clear_filter)

      .def("clear_filters", &segsrv_t::clear_filters)

      .def("set_epoch_size", &segsrv_t::set_epoch_size)

      .def("calc_bands",
           &segsrv_t::calc_bands) // say which channels to do this for
      .def("calc_hjorths", &segsrv_t::calc_hjorths)

      .def("nepochs", &segsrv_t::nepochs)

      .def("get_epoch_size", &segsrv_t::get_epoch_size)
      //    .def( "get_epoch_timetrack" , &segsrv_t::get_epoch_timetrack )

      .def("get_bands", &segsrv_t::get_bands) // actually return the final epoch
                                              // x band matrix for channel ch
      .def("get_hjorths", &segsrv_t::get_hjorths)

      //    .def( "get_ungapped_total_sec" , &segsrv_t::get_ungapped_total_sec )

      .def("get_total_sec", &segsrv_t::get_total_sec)

      .def("get_total_sec_original", &segsrv_t::get_total_sec_original)

      .def("is_window_valid", &segsrv_t::is_window_valid)

      .def("get_window_left", &segsrv_t::get_window_left)

      .def("get_window_right", &segsrv_t::get_window_right)

      .def("get_window_left_hms", &segsrv_t::get_window_left_hms)

      .def("get_window_right_hms", &segsrv_t::get_window_right_hms)

      .def("get_clock_ticks", &segsrv_t::get_clock_ticks)

      .def("get_hour_ticks", &segsrv_t::get_hour_ticks)

      .def("get_window_phys_range", &segsrv_t::get_window_phys_range)

      .def("get_ylabel", &segsrv_t::get_ylabel)

      .def("throttle", &segsrv_t::throttle)

      .def("input_throttle", &segsrv_t::input_throttle)

      .def("summary_threshold_mins", &segsrv_t::summary_threshold_mins)

      .def("serve_raw_signals", &segsrv_t::serve_raw_signals)

      .def("get_summary_stats", &segsrv_t::get_summary_stats)

      .def("get_summary_timetrack", &segsrv_t::get_summary_timetrack)

      .def("compile_evts", &segsrv_t::compile_evts)

      .def("get_evnts_xaxes", &segsrv_t::get_evnts_xaxes)

      .def("get_evnts_yaxes", &segsrv_t::get_evnts_yaxes)

      .def("set_evnt_format6", &segsrv_t::set_annot_format6)

      .def("set_clip_xaxes", &segsrv_t::set_clip_xaxes)

      .def("get_evnts_xaxes_ends", &segsrv_t::get_evnts_xaxes_ends)

      .def("get_evnts_yaxes_ends", &segsrv_t::get_evnts_yaxes_ends)

      .def("fetch_all_annots", &segsrv_t::fetch_all_evts)

      .def("fetch_annots", &segsrv_t::fetch_evts)

      .def("fetch_all_annots_with_inst_ids",
           &segsrv_t::fetch_all_evts_with_inst_ids)

      .def("queue_edit",         &segsrv_t::queue_edit,
           "Queue an annot_edit for later application", "edit"_a)

      .def("clear_edits",        &segsrv_t::clear_edits,
           "Discard all queued annotation edits")

      .def("apply_annot_edits",  &segsrv_t::apply_annot_edits,
           "Apply all queued edits; returns count of instances changed/deleted",
           "classes"_a = std::vector<std::string>{})

      .def("set_psd_mode",  &segsrv_t::set_psd_mode,
           "Enable/disable on-the-fly PSD computation inside get_scaled_signal()", "on"_a)

      .def("get_psd_mode",  &segsrv_t::get_psd_mode)

      .def("get_psd_freqs", &segsrv_t::get_psd_freqs,
           "Return cached PSD frequency axis (Hz) for channel ch", "ch"_a)

      .def("get_psd_power", &segsrv_t::get_psd_power,
           "Return cached PSD power values for channel ch", "ch"_a);
}
