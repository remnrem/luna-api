cmake_minimum_required(VERSION 3.15...3.26)
project(${SKBUILD_PROJECT_NAME} LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

set(PYBIND11_NEWPYTHON ON)
find_package(pybind11 CONFIG REQUIRED)

# Local and macOS wheel builds: native dependencies are staged in depends/
# (see build-macos.sh and LOCAL-BUILDS.org).
set(LUNAPI_DEPENDS_DIR "$ENV{GITHUB_WORKSPACE}/depends")
if("$ENV{GITHUB_WORKSPACE}" STREQUAL "" OR NOT EXISTS "${LUNAPI_DEPENDS_DIR}")
  set(LUNAPI_DEPENDS_DIR "${CMAKE_SOURCE_DIR}/depends")
endif()

include_directories("/usr/local/include/eigen3")
include_directories("/opt/homebrew/include/eigen3")
include_directories("/usr/local/include/")

include("${CMAKE_SOURCE_DIR}/cmake/LunapiNative.cmake")

pybind11_add_module( lunapi0 src/lunapi/lunapi0.cpp )
lunapi_configure_native( lunapi0 )

install(TARGETS lunapi0 LIBRARY DESTINATION lunapi )
if(LUNAPI_ORT)
  install(FILES "${LUNAPI_ORT_LIBRARY}" DESTINATION lunapi)
endif()
