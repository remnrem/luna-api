# Shared native-dependency configuration for the lunapi0 extension.
#
# Every CMakeLists variant sets LUNAPI_DEPENDS_DIR (and optionally
# LUNAPI_LUNA_BASE_DIR) and then calls lunapi_configure_native(lunapi0).
#
# Link order is expressed through imported-target dependencies:
#   lunapi0 -> libluna -> { DuckDB SDK, LightGBM, FFTW, Threads, [ORT] }
# so static archives always follow the archive that references them, without
# relying on platform-specific linker rescans.
#
# DuckDB (result databases and Parquet) is ON by default. An explicit
# LUNAPI_DUCKDB=0 developer build keeps SQLite output and fails clearly when
# DuckDB output is requested; it never falls back silently.

include_guard(GLOBAL)

set(LUNAPI_DUCKDB_DEFAULT ON)
if(DEFINED ENV{LUNAPI_DUCKDB} AND "$ENV{LUNAPI_DUCKDB}" STREQUAL "0")
  set(LUNAPI_DUCKDB_DEFAULT OFF)
endif()
option(LUNAPI_DUCKDB "Link the static DuckDB SDK used by libluna (DUCKDB=1)" ${LUNAPI_DUCKDB_DEFAULT})

set(LUNAPI_ORT_DEFAULT OFF)
if("$ENV{LUNAPI_ORT}" STREQUAL "1")
  set(LUNAPI_ORT_DEFAULT ON)
endif()
option(LUNAPI_ORT "Enable ONNX Runtime support" ${LUNAPI_ORT_DEFAULT})

# Optional: system libraries required by the DuckDB static archive. The SDK
# builder records them in duckdb-sdk/lunapi-link.txt; these are the fallbacks
# for the pinned DuckDB 2.0.1 CMake target.
set(LUNAPI_DUCKDB_SYSTEM_LIBS "" CACHE STRING "Override DuckDB system link libraries (;-separated)")

function(_lunapi_read_flag file out)
  if(EXISTS "${file}")
    file(STRINGS "${file}" value LIMIT_COUNT 1)
    string(STRIP "${value}" value)
    set(${out} "${value}" PARENT_SCOPE)
  else()
    set(${out} "" PARENT_SCOPE)
  endif()
endfunction()

function(_lunapi_find_archive out dir)
  set(found "")
  foreach(name IN LISTS ARGN)
    foreach(sub "" "lib/")
      if(NOT found AND EXISTS "${dir}/${sub}${name}")
        set(found "${dir}/${sub}${name}")
      endif()
    endforeach()
  endforeach()
  set(${out} "${found}" PARENT_SCOPE)
endfunction()

function(lunapi_configure_native target)
  if(NOT LUNAPI_DEPENDS_DIR)
    message(FATAL_ERROR "LUNAPI_DEPENDS_DIR must be set before lunapi_configure_native()")
  endif()
  if(NOT LUNAPI_LUNA_BASE_DIR)
    set(LUNAPI_LUNA_BASE_DIR "${LUNAPI_DEPENDS_DIR}/luna-base")
  endif()

  find_package(Threads REQUIRED)

  if(MSVC)
    set(luna_archive_names libluna.lib luna.lib)
    set(lgbm_archive_names lib_lightgbm.lib lightgbm.lib)
    set(fftw_archive_names libfftw3-3.lib fftw3.lib)
    set(duck_archive_names duckdb_static.lib libduckdb_static.lib)
  else()
    set(luna_archive_names libluna.a)
    set(lgbm_archive_names lib_lightgbm.a)
    set(fftw_archive_names libfftw3.a)
    set(duck_archive_names libduckdb_static.a)
  endif()

  _lunapi_find_archive(LUNA_ARCHIVE "${LUNAPI_DEPENDS_DIR}" ${luna_archive_names})
  _lunapi_find_archive(LGBM_ARCHIVE "${LUNAPI_DEPENDS_DIR}" ${lgbm_archive_names})
  _lunapi_find_archive(FFTW_ARCHIVE "${LUNAPI_DEPENDS_DIR}" ${fftw_archive_names})
  foreach(lib LUNA LGBM FFTW)
    if(NOT ${lib}_ARCHIVE)
      message(FATAL_ERROR "lunapi: missing ${lib} archive under ${LUNAPI_DEPENDS_DIR}")
    endif()
  endforeach()

  # ---- feature manifests written by the native build scripts ----------------
  _lunapi_read_flag("${LUNAPI_DEPENDS_DIR}/libluna-ort" luna_ort)
  if(NOT luna_ort STREQUAL "")
    if((LUNAPI_ORT AND NOT luna_ort) OR (NOT LUNAPI_ORT AND luna_ort))
      message(FATAL_ERROR "libluna ORT=${luna_ort} differs from LUNAPI_ORT; rebuild native dependencies with the matching setting")
    endif()
  endif()
  _lunapi_read_flag("${LUNAPI_DEPENDS_DIR}/libluna-duckdb" luna_duckdb)
  if(luna_duckdb STREQUAL "")
    message(WARNING "lunapi: ${LUNAPI_DEPENDS_DIR}/libluna-duckdb not found; assuming libluna was built with DUCKDB=${LUNAPI_DUCKDB}")
  elseif((LUNAPI_DUCKDB AND NOT luna_duckdb) OR (NOT LUNAPI_DUCKDB AND luna_duckdb))
    message(FATAL_ERROR "libluna DUCKDB=${luna_duckdb} differs from LUNAPI_DUCKDB; rebuild libluna with the matching setting")
  endif()

  # ---- imported targets ------------------------------------------------------
  add_library(lunapi_fftw3 STATIC IMPORTED GLOBAL)
  set_target_properties(lunapi_fftw3 PROPERTIES IMPORTED_LOCATION "${FFTW_ARCHIVE}")
  add_library(lunapi_lightgbm STATIC IMPORTED GLOBAL)
  set_target_properties(lunapi_lightgbm PROPERTIES
    IMPORTED_LOCATION "${LGBM_ARCHIVE}"
    INTERFACE_LINK_LIBRARIES Threads::Threads)   # std::thread, even with OpenMP off

  set(luna_deps lunapi_lightgbm lunapi_fftw3 Threads::Threads)
  set(luna_defs "")

  if(LUNAPI_DUCKDB)
    set(LUNAPI_DUCKDB_DIR "$ENV{LUNAPI_DUCKDB_DIR}")
    if(NOT LUNAPI_DUCKDB_DIR)
      set(LUNAPI_DUCKDB_DIR "${LUNAPI_DEPENDS_DIR}/duckdb")
    endif()
    _lunapi_find_archive(DUCK_ARCHIVE "${LUNAPI_DUCKDB_DIR}" ${duck_archive_names})
    if(NOT DUCK_ARCHIVE OR NOT EXISTS "${LUNAPI_DUCKDB_DIR}/include/duckdb.h")
      message(FATAL_ERROR "lunapi: DuckDB SDK not found at ${LUNAPI_DUCKDB_DIR} (set LUNAPI_DUCKDB_DIR, or LUNAPI_DUCKDB=0 for an SQLite-only developer build)")
    endif()
    if(NOT EXISTS "${LUNAPI_DUCKDB_DIR}/include/luna_duckdb_static.h")
      message(FATAL_ERROR "lunapi: ${LUNAPI_DUCKDB_DIR} lacks the static extension registry (luna_duckdb_static.h); "
                          "build it with luna-base scripts/ci/build_duckdb.py")
    endif()
    set(duck_system "${LUNAPI_DUCKDB_SYSTEM_LIBS}")
    if(NOT duck_system AND EXISTS "${LUNAPI_DUCKDB_DIR}/lunapi-link.txt")
      file(STRINGS "${LUNAPI_DUCKDB_DIR}/lunapi-link.txt" duck_system)
    endif()
    if(NOT duck_system)
      if(WIN32)
        set(duck_system ws2_32 rstrtmgr bcrypt)
      elseif(CMAKE_SYSTEM_NAME STREQUAL "Linux")
        set(duck_system ${CMAKE_DL_LIBS})
      endif()
    endif()
    add_library(lunapi_duckdb STATIC IMPORTED GLOBAL)
    set_target_properties(lunapi_duckdb PROPERTIES
      IMPORTED_LOCATION "${DUCK_ARCHIVE}"
      INTERFACE_INCLUDE_DIRECTORIES "${LUNAPI_DUCKDB_DIR}/include"
      INTERFACE_COMPILE_DEFINITIONS "DUCKDB_STATIC_BUILD;LUNA_DUCKDB_STATIC_EXTENSIONS"
      INTERFACE_LINK_LIBRARIES "Threads::Threads;${duck_system}")
    list(PREPEND luna_deps lunapi_duckdb)
    list(APPEND luna_defs HAS_DUCKDB)
    message(STATUS "lunapi: DuckDB SDK ${DUCK_ARCHIVE}")
  else()
    message(STATUS "lunapi: DuckDB disabled (SQLite-only developer build)")
  endif()

  if(LUNAPI_ORT)
    set(ORT_ROOT "${LUNAPI_DEPENDS_DIR}/onnxruntime")
    if(APPLE)
      set(ort_lib "${ORT_ROOT}/lib/libonnxruntime.dylib")
    elseif(WIN32)
      set(ort_lib "${ORT_ROOT}/lib/onnxruntime.lib")
    else()
      set(ort_lib "${ORT_ROOT}/lib/libonnxruntime.so")
    endif()
    if(NOT EXISTS "${ort_lib}")
      message(FATAL_ERROR "ONNX Runtime shared library not found at ${ort_lib}")
    endif()
    add_library(lunapi_onnxruntime SHARED IMPORTED GLOBAL)
    if(WIN32)
      set_target_properties(lunapi_onnxruntime PROPERTIES IMPORTED_IMPLIB "${ort_lib}")
    else()
      set_target_properties(lunapi_onnxruntime PROPERTIES IMPORTED_LOCATION "${ort_lib}")
    endif()
    set_target_properties(lunapi_onnxruntime PROPERTIES INTERFACE_INCLUDE_DIRECTORIES "${ORT_ROOT}/include")
    list(APPEND luna_deps lunapi_onnxruntime)
    set(LUNAPI_ORT_LIBRARY "${ort_lib}" PARENT_SCOPE)
  endif()

  add_library(lunapi_luna STATIC IMPORTED GLOBAL)
  set_target_properties(lunapi_luna PROPERTIES
    IMPORTED_LOCATION "${LUNA_ARCHIVE}"
    INTERFACE_INCLUDE_DIRECTORIES "${LUNAPI_LUNA_BASE_DIR};${LUNAPI_LUNA_BASE_DIR}/stats"
    INTERFACE_LINK_LIBRARIES "${luna_deps}")

  target_link_libraries(${target} PRIVATE lunapi_luna)
  target_compile_definitions(${target} PRIVATE ${luna_defs})
  if(EXISTS "${LUNAPI_DEPENDS_DIR}/LightGBM/include")
    target_include_directories(${target} PRIVATE "${LUNAPI_DEPENDS_DIR}/LightGBM/include")
  endif()
  if(EXISTS "${LUNAPI_DEPENDS_DIR}/include")
    target_include_directories(${target} PRIVATE "${LUNAPI_DEPENDS_DIR}/include")
  endif()

  # Keep embedded DuckDB/LightGBM/FFTW implementation symbols private to the
  # extension so they cannot interpose on another copy (for example the
  # separately installed Python duckdb package) loaded into the same process.
  if(APPLE)
    target_link_options(${target} PRIVATE "LINKER:-exported_symbol,_PyInit_${target}")
  elseif(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_link_options(${target} PRIVATE "LINKER:--exclude-libs,ALL")
  endif()

  if(LUNAPI_ORT AND NOT WIN32)
    if(APPLE)
      set(origin "@loader_path")
    else()
      set(origin "$ORIGIN")
    endif()
    set_target_properties(${target} PROPERTIES BUILD_RPATH "${ORT_ROOT}/lib" INSTALL_RPATH "${origin}")
  endif()

  # Recorded in the module for lunapi.capabilities().
  _lunapi_read_flag("${LUNAPI_DEPENDS_DIR}/libluna-revision" luna_revision)
  target_compile_definitions(${target} PRIVATE "LUNAPI_LUNA_BASE_REVISION=\"${luna_revision}\"")
endfunction()
