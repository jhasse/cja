cmake_minimum_required(VERSION 3.24)
project(externalproject C)

include(ExternalProject)
set(cjson_library
    lib/${CMAKE_STATIC_LIBRARY_PREFIX}cjson${CMAKE_STATIC_LIBRARY_SUFFIX})
ExternalProject_Add(
  cjson_project
  URL https://github.com/DaveGamble/cJSON/archive/refs/tags/v1.7.19.tar.gz
  URL_HASH
    SHA256=7fa616e3046edfa7a28a32d5f9eacfd23f92900fe1f8ccd988c1662f30454562
  CMAKE_ARGS -DCMAKE_INSTALL_PREFIX=<INSTALL_DIR> -DCMAKE_INSTALL_LIBDIR=lib
             -DBUILD_SHARED_LIBS=OFF -DENABLE_CJSON_TEST=OFF
  BUILD_BYPRODUCTS <INSTALL_DIR>/${cjson_library})
ExternalProject_Get_Property(cjson_project INSTALL_DIR)

# The headers are only there once the external project is built
file(MAKE_DIRECTORY ${INSTALL_DIR}/include)
add_library(cjson STATIC IMPORTED)
set_target_properties(
  cjson PROPERTIES IMPORTED_LOCATION ${INSTALL_DIR}/${cjson_library}
                   INTERFACE_INCLUDE_DIRECTORIES ${INSTALL_DIR}/include)
add_dependencies(cjson cjson_project)

add_executable(externalproject main.c)
target_link_libraries(externalproject PRIVATE cjson)
