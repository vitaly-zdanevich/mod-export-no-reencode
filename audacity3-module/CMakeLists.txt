cmake_minimum_required(VERSION 3.16)
project(mod-export-no-reencode LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

# Pure C++17 core library (no Audacity or wxWidgets headers)
add_library(no_reencode_core STATIC NoReencodeCore.cpp)
target_include_directories(no_reencode_core PUBLIC "${CMAKE_CURRENT_SOURCE_DIR}")
set_target_properties(no_reencode_core PROPERTIES POSITION_INDEPENDENT_CODE ON)
target_compile_options(no_reencode_core PRIVATE -Wall -Wextra)

# Standalone C++ unit + real MP3 E2E test executable (runs in CI without Audacity)
add_executable(test_no_reencode_core test_no_reencode_core.cpp)
target_link_libraries(test_no_reencode_core PRIVATE no_reencode_core)
target_compile_options(test_no_reencode_core PRIVATE -Wall -Wextra)
enable_testing()
add_test(NAME no_reencode_core_tests COMMAND test_no_reencode_core)

# Optional Audacity 3 native module target (mod-export-no-reencode.so)
set(AUDACITY_HEADERS_DIR "" CACHE PATH "Path to Audacity 3.7.x source tree containing libraries/lib-*")
set(AUDACITY_LIB_DIR "" CACHE PATH "Directory containing installed Audacity lib-*.so (e.g. /usr/lib64/audacity)")
set(AUDACITY_VERSION_STRING "3.7.7" CACHE STRING "Audacity version string returned by GetVersionString()")

if(AUDACITY_HEADERS_DIR AND AUDACITY_LIB_DIR)
    if(NOT WX_CONFIG_BIN AND DEFINED ENV{WX_CONFIG} AND NOT "$ENV{WX_CONFIG}" STREQUAL "")
        set(WX_CONFIG_BIN "$ENV{WX_CONFIG}" CACHE FILEPATH "Path to wx-config executable")
    endif()
    if(NOT WX_CONFIG_BIN)
        find_program(WX_CONFIG_BIN wx-config REQUIRED)
    endif()
    execute_process(
        COMMAND "${WX_CONFIG_BIN}" --cxxflags
        OUTPUT_VARIABLE WX_CXXFLAGS_STR
        OUTPUT_STRIP_TRAILING_WHITESPACE
        RESULT_VARIABLE WX_CXX_RC
    )
    execute_process(
        COMMAND "${WX_CONFIG_BIN}" --libs base,core
        OUTPUT_VARIABLE WX_LIBS_STR
        OUTPUT_STRIP_TRAILING_WHITESPACE
        RESULT_VARIABLE WX_LIBS_RC
    )
    if(NOT WX_CXX_RC EQUAL 0 OR NOT WX_LIBS_RC EQUAL 0)
        message(FATAL_ERROR "wx-config failed (make sure wxGTK 3.2 dev files are installed)")
    endif()
    separate_arguments(WX_CXXFLAGS UNIX_COMMAND "${WX_CXXFLAGS_STR}")
    separate_arguments(WX_LIBS UNIX_COMMAND "${WX_LIBS_STR}")

    add_library(mod-export-no-reencode MODULE ModExportNoReencode.cpp)
    set_target_properties(mod-export-no-reencode PROPERTIES
        PREFIX ""
        OUTPUT_NAME "mod-export-no-reencode"
        BUILD_RPATH "${AUDACITY_LIB_DIR}"
        INSTALL_RPATH "${AUDACITY_LIB_DIR}"
    )

    target_link_libraries(mod-export-no-reencode PRIVATE no_reencode_core ${WX_LIBS} ${CMAKE_DL_LIBS})
    target_compile_options(mod-export-no-reencode PRIVATE ${WX_CXXFLAGS} -Wall -Wextra)
    target_compile_definitions(mod-export-no-reencode PRIVATE
        "AUDACITY_VERSION_STRING=L\"${AUDACITY_VERSION_STRING}\""
    )

    # Add every libraries/lib-* include dir and its *_API visibility macro
    file(GLOB LIB_DIRS LIST_DIRECTORIES true "${AUDACITY_HEADERS_DIR}/libraries/lib-*")
    foreach(DIR ${LIB_DIRS})
        if(IS_DIRECTORY "${DIR}")
            target_include_directories(mod-export-no-reencode SYSTEM PRIVATE "${DIR}")
            if(IS_DIRECTORY "${DIR}/widgets")
                target_include_directories(mod-export-no-reencode SYSTEM PRIVATE "${DIR}/widgets")
            endif()
            get_filename_component(DIR_NAME "${DIR}" NAME)
            string(REGEX REPLACE "^lib-" "" SYM "${DIR_NAME}")
            string(TOUPPER "${SYM}" SYM)
            string(REPLACE "-" "_" SYM "${SYM}")
            target_compile_definitions(mod-export-no-reencode PRIVATE "${SYM}_API=__attribute__((visibility(\"default\")))")
        endif()
    endforeach()

    # Link only the Audacity shared libraries referenced by ModExportNoReencode.cpp
    set(AUDACITY_REQUIRED_LIBS
        lib-basic-ui.so
        lib-channel.so
        lib-files.so
        lib-label-track.so
        lib-math.so
        lib-menus.so
        lib-mixer.so
        lib-playable-track.so
        lib-preferences.so
        lib-project.so
        lib-project-history.so
        lib-realtime-effects.so
        lib-registries.so
        lib-sample-track.so
        lib-strings.so
        lib-tags.so
        lib-time-frequency-selection.so
        lib-track.so
        lib-utility.so
        lib-wave-track.so
    )
    foreach(LIB_FILE ${AUDACITY_REQUIRED_LIBS})
        set(FULL_LIB "${AUDACITY_LIB_DIR}/${LIB_FILE}")
        if(EXISTS "${FULL_LIB}")
            target_link_libraries(mod-export-no-reencode PRIVATE "${FULL_LIB}")
        else()
            message(FATAL_ERROR "Missing required Audacity library: ${FULL_LIB}")
        endif()
    endforeach()

    # Fail link if any symbol is unresolved
    target_link_options(mod-export-no-reencode PRIVATE "-Wl,--no-undefined")
endif()
