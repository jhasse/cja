from dataclasses import dataclass, field
from pathlib import Path


def imported_property(
    properties: dict[str, str], name: str, build_type: str
) -> str | None:
    """A property of an imported target that can be set per configuration,
    e.g. IMPORTED_LOCATION.

    Like in CMake, that's <name>_<CONFIG> of the build type, else <name>,
    else the one of the first configuration in IMPORTED_CONFIGURATIONS that
    has it. Unlike CMake, any other configuration will do after that: cja
    builds for Debug by default, while a package may only have set
    IMPORTED_LOCATION_RELEASE.
    """
    configurations = properties.get("IMPORTED_CONFIGURATIONS", "")
    suffixes = [f"_{build_type}", "", *(f"_{c}" for c in configurations.split(";"))]
    for suffix in suffixes:
        value = properties.get(f"{name}{suffix.upper()}")
        if value:
            return value
    return next(
        (value for key, value in properties.items() if key.startswith(f"{name}_") and value),
        None,
    )


@dataclass
class BuildEventCommand:
    """A command of add_custom_command(TARGET ... PRE_BUILD|PRE_LINK|POST_BUILD)."""

    command: list[str]
    working_directory: str
    verbatim: bool = False


@dataclass
class Library:
    """A library target."""

    name: str
    sources: list[str]
    # STATIC, SHARED, OBJECT, MODULE, or INTERFACE. An imported one can be
    # UNKNOWN, too.
    lib_type: str = "STATIC"
    # INTERFACE/PUBLIC sources, compiled into every target that uses this library
    interface_sources: list[str] = field(default_factory=list)
    defined_file: Path | None = None
    defined_line: int = 0
    # The directory the target was created in (its CMAKE_CURRENT_SOURCE_DIR)
    source_dir: Path | None = None
    binary_dir: str = ""
    compile_features: list[str] = field(default_factory=list)  # PRIVATE features
    public_compile_features: list[str] = field(default_factory=list)  # PUBLIC features
    include_directories: list[str] = field(default_factory=list)  # PRIVATE includes
    public_include_directories: list[str] = field(
        default_factory=list
    )  # PUBLIC includes
    # Which of the include directories are system ones (-isystem), i.e. its
    # SYSTEM_INCLUDE_DIRECTORIES and INTERFACE_SYSTEM_INCLUDE_DIRECTORIES
    system_include_directories: list[str] = field(default_factory=list)
    public_system_include_directories: list[str] = field(default_factory=list)
    compile_definitions: list[str] = field(default_factory=list)  # PRIVATE definitions
    public_compile_definitions: list[str] = field(
        default_factory=list
    )  # PUBLIC definitions
    compile_options: list[str] = field(default_factory=list)  # PRIVATE options
    public_compile_options: list[str] = field(default_factory=list)  # PUBLIC options
    link_directories: list[str] = field(
        default_factory=list
    )  # PRIVATE link directories
    public_link_directories: list[str] = field(
        default_factory=list
    )  # PUBLIC link directories
    link_libraries: list[str] = field(default_factory=list)
    public_link_libraries: list[str] = field(default_factory=list)
    link_options: list[str] = field(default_factory=list)  # PRIVATE link options
    public_link_options: list[str] = field(default_factory=list)  # PUBLIC options
    # The INTERFACE_* properties as they were set, which install(EXPORT) writes:
    # what's in the fields above has its $<BUILD_INTERFACE:...> evaluated and
    # its $<INSTALL_INTERFACE:...> removed. Only the ones in EXPORTED_AS_SET.
    export_interface: dict[str, list[str]] = field(default_factory=dict)
    properties: dict[str, str] = field(default_factory=dict)
    is_alias: bool = False
    alias_for: str | None = None
    dependencies: list[str] = field(default_factory=list)
    post_build_commands: list[BuildEventCommand] = field(default_factory=list)
    pre_build_commands: list[BuildEventCommand] = field(default_factory=list)
    pre_link_commands: list[BuildEventCommand] = field(default_factory=list)
    # Files that the PRE_BUILD and PRE_LINK commands may write
    pre_link_byproducts: list[str] = field(default_factory=list)

    @property
    def imported(self) -> bool:
        """Whether it's from add_library(... IMPORTED): a file from elsewhere
        that isn't built here."""
        return self.properties.get("IMPORTED") == "TRUE"

    def imported_location(
        self, build_type: str, name: str = "IMPORTED_LOCATION"
    ) -> str | None:
        """The file of an imported library, or with ``name`` another file of
        it that's set per configuration."""
        value = imported_property(self.properties, name, build_type)
        return value.replace("\\", "/") if value else None

    def imported_file(self, build_type: str) -> str | None:
        """The file that's linked for an imported library.

        Like in CMake, that's the import library of a shared one if it has
        one, and its location otherwise.
        """
        names = ["IMPORTED_LOCATION", "IMPORTED_IMPLIB"]
        if self.lib_type == "SHARED":
            names.reverse()
        for name in names:
            value = self.imported_location(build_type, name)
            if value:
                return value
        return None


@dataclass
class Executable:
    """An executable target."""

    name: str
    sources: list[str]
    defined_file: Path | None = None
    defined_line: int = 0
    # The directory the target was created in (its CMAKE_CURRENT_SOURCE_DIR)
    source_dir: Path | None = None
    binary_dir: str = ""
    directory_depth: int = 0
    link_libraries: list[str] = field(default_factory=list)
    compile_features: list[str] = field(default_factory=list)
    include_directories: list[str] = field(default_factory=list)
    # Which of the include directories are system ones (-isystem)
    system_include_directories: list[str] = field(default_factory=list)
    compile_definitions: list[str] = field(default_factory=list)
    compile_options: list[str] = field(default_factory=list)
    link_directories: list[str] = field(default_factory=list)
    link_options: list[str] = field(default_factory=list)
    properties: dict[str, str] = field(default_factory=dict)
    dependencies: list[str] = field(default_factory=list)
    post_build_commands: list[BuildEventCommand] = field(default_factory=list)
    # Files that the POST_BUILD commands may write, kept like the outputs of
    # a custom command
    post_build_byproducts: list[str] = field(default_factory=list)
    pre_build_commands: list[BuildEventCommand] = field(default_factory=list)
    pre_link_commands: list[BuildEventCommand] = field(default_factory=list)
    # Files that the PRE_BUILD and PRE_LINK commands may write
    pre_link_byproducts: list[str] = field(default_factory=list)


@dataclass
class ImportedTarget:
    """An imported target that only carries flags, e.g. from pkg-config or one
    of cja's own find_package() implementations, or an imported executable.

    The imported libraries of add_library() are Library objects instead.
    """

    cflags: str = ""  # Compile flags (e.g., -I/path/to/include)
    libs: str = ""  # Link flags (e.g., -lgtest -pthread)
    compile_features: list[str] = field(default_factory=list)  # INTERFACE ones
    # Imported targets in INTERFACE_LINK_LIBRARIES, resolved when generating
    link_targets: list[str] = field(default_factory=list)
    # Properties as set, for get_target_property() and $<TARGET_PROPERTY:...>
    properties: dict[str, str] = field(default_factory=dict)
    # From add_executable(... IMPORTED): runs in commands instead of linking
    executable: bool = False

    def location(self, build_type: str) -> str | None:
        """The file of an imported executable."""
        location = imported_property(self.properties, "IMPORTED_LOCATION", build_type)
        return location.replace("\\", "/") if location else None


# The properties that Library.export_interface records
EXPORTED_AS_SET = frozenset(
    {
        "INTERFACE_INCLUDE_DIRECTORIES",
        "INTERFACE_COMPILE_DEFINITIONS",
        "INTERFACE_LINK_LIBRARIES",
    }
)


@dataclass
class InstallTarget:
    """What an install(TARGETS) installs."""

    targets: list[str]
    # Of all kinds of files, unless ``destinations`` has one for the kind
    destination: str
    # By the kind of file: RUNTIME, LIBRARY or ARCHIVE
    destinations: dict[str, str] = field(default_factory=dict)
    # The directories of INCLUDES DESTINATION, which exported targets get
    includes: list[str] = field(default_factory=list)
    export: str = ""
    # The source directory that the command is in
    directory: Path | None = None
    # Of all kinds of files, unless ``components`` has one for the kind
    component: str = "Unspecified"
    components: dict[str, str] = field(default_factory=dict)
    # The kinds of files that only their component installs
    exclude_from_all: set[str] = field(default_factory=set)


@dataclass
class InstallFiles:
    """What an install(FILES) or install(PROGRAMS) installs."""

    files: list[str]
    destination: str
    rename: str = ""
    programs: bool = False
    optional: bool = False
    directory: Path | None = None
    component: str = "Unspecified"
    # Only the component installs it
    exclude_from_all: bool = False


@dataclass
class InstallDirectory:
    """What an install(DIRECTORY) installs."""

    directories: list[str]
    destination: str
    # Only the files that match one of the patterns
    files_matching: bool = False
    # (pattern, whether it's a regular expression, whether it excludes)
    patterns: list[tuple[str, bool, bool]] = field(default_factory=list)
    optional: bool = False
    directory: Path | None = None
    component: str = "Unspecified"
    # Only the component installs it
    exclude_from_all: bool = False


@dataclass
class InstallExport:
    """The file of imported targets that an install(EXPORT) installs."""

    name: str
    destination: str
    namespace: str = ""
    file: str = ""
    directory: Path | None = None
    component: str = "Unspecified"
    # Only the component installs it
    exclude_from_all: bool = False


# Target properties that are stored in fields of Library and Executable instead
# of their ``properties``. Executables only have the non-INTERFACE fields.
TARGET_PROPERTY_FIELDS = {
    "SOURCES": "sources",
    "INTERFACE_SOURCES": "interface_sources",
    "INCLUDE_DIRECTORIES": "include_directories",
    "INTERFACE_INCLUDE_DIRECTORIES": "public_include_directories",
    "COMPILE_DEFINITIONS": "compile_definitions",
    "INTERFACE_COMPILE_DEFINITIONS": "public_compile_definitions",
    "COMPILE_OPTIONS": "compile_options",
    "INTERFACE_COMPILE_OPTIONS": "public_compile_options",
    "COMPILE_FEATURES": "compile_features",
    "INTERFACE_COMPILE_FEATURES": "public_compile_features",
    "LINK_LIBRARIES": "link_libraries",
    "INTERFACE_LINK_LIBRARIES": "public_link_libraries",
    "LINK_OPTIONS": "link_options",
    "INTERFACE_LINK_OPTIONS": "public_link_options",
    "LINK_DIRECTORIES": "link_directories",
    "INTERFACE_LINK_DIRECTORIES": "public_link_directories",
}
