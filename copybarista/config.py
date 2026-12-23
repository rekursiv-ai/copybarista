"""Configuration loading and validation."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from pathlib import Path, PurePosixPath
from typing import Final, Literal, Protocol, cast

import json
import re
import tomllib

from copybarista.errors import ConfigError, GlobError
from copybarista.globs import Globstar, validate_pattern
from copybarista.template import compile_module_replace, compile_replace


TransformType = Literal[
    "replace",
    "ruff_format",
    "biome_format",
    "strip_block",
    "move",
    "internal_lines",
    "uncomment",
]
DEFAULT_GIT_BRANCH: Final = "main"

# Formatters run a tool over the staged tree: no text-level form, so import
# never reverses them, and replaying earlier transforms skips them.
FORMAT_TRANSFORMS: Final[frozenset[TransformType]] = frozenset(
    {"ruff_format", "biome_format"},
)

# Python build artifacts, caches, and local virtualenvs that must never be swept
# into an export. A local `uv sync`/`pytest` run in the source tree (or in a
# verbatim `.export/` staging dir) leaves these behind; the `.venv` in particular
# holds symlinks pointing outside the source root, which the export symlink guard
# rejects outright. An export selection or `[[files.copy]]` prepends these only
# when it opts in with `use_default_python_excludes = true`. This is the
# single source of truth for Python artifacts; `sync_setup.CONTROL_EXCLUDES`
# separately covers the copybarista control files. Each `dir/**` entry matches the
# directory's contents at the selection root and, via its `**/dir/**` sibling, at
# any depth; a bare directory node with no contents (or a same-named file) is not
# matched, which is harmless because the export walker never stages empty dirs.
DEFAULT_PYTHON_EXCLUDES: Final = (
    ".venv/**",
    "**/.venv/**",
    "__pycache__/**",
    "**/__pycache__/**",
    ".ruff_cache/**",
    "**/.ruff_cache/**",
    ".pytest_cache/**",
    "**/.pytest_cache/**",
    ".mypy_cache/**",
    "**/.mypy_cache/**",
    ".hypothesis/**",
    "**/.hypothesis/**",
    "*.pyc",
    "**/*.pyc",
    "*.egg-info/**",
    "**/*.egg-info/**",
    "build/**",
    "**/build/**",
    "dist/**",
    "**/dist/**",
    "htmlcov/**",
    "**/htmlcov/**",
    ".coverage",
    "**/.coverage",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class FolderDestination:
    """Local folder destination config.

    The folder destination is the simplest publishing target and is also used
    by verification paths that compare transformed trees before opening PRs.
    """

    path: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class GitDestination:
    """Git destination config.

    Git export writes the same staged tree as folder export, but publishes it
    as one branch update. Committer fields are optional so CI can either supply
    them in config or rely on repository Git config.
    """

    url: str = ""

    branch: str = DEFAULT_GIT_BRANCH

    committer_name: str = ""

    committer_email: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class FileCopy:
    """Additional repo-relative files to assemble into the exported tree."""

    source: str

    destination: str

    include: tuple[str, ...] = ("**",)

    exclude: tuple[str, ...] = ()

    use_default_python_excludes: bool = False

    def effective_exclude(self) -> tuple[str, ...]:
        """Return exclude patterns with default Python artifacts prepended.

        Returns:
          result: The tuple[str, ...].

        """
        if not self.use_default_python_excludes:
            return self.exclude
        return DEFAULT_PYTHON_EXCLUDES + self.exclude


@dataclass(frozen=True, slots=True, kw_only=True)
class FileWrite:
    """Generated file to materialize into the exported tree."""

    path: str

    content: str


@dataclass(frozen=True, slots=True, kw_only=True)
class FileMove:
    """One ordered source-root placement move for the main file selection.

    ``moves`` replaces the older ``destination_prefix`` + ``keep_at_root`` pair
    with an ordered list that mirrors the ``core.move`` sequence of a
    ``copy.bara.sky`` config 1:1. Each move relocates a source-root-relative
    subtree to a public destination; moves apply top to bottom, so a whole-tree
    package move (``path = ""``) followed by per-subtree back-moves
    (``path = "docs", destination = "docs"``) reproduce the blanket-prefix +
    keep-at-root behavior without any special-cased field.

    Attributes:
      path: Source-root-relative subtree to relocate. ``""`` is the whole tree.
      destination: Public destination path. ``""`` is the export root.

    """

    path: str

    destination: str


@dataclass(frozen=True, slots=True, kw_only=True)
class FileRelocation:
    """Import-only map for a public tree whose source moved within the monorepo.

    The export no longer ships ``public``, but the public repository may still
    hold it, and an edit there must land at ``source``, not at the stale
    identity path. Deleting ``public`` imports as a no-op: it is the export
    retiring its copy, not a request to delete the new home.

    Attributes:
      public: Public-root-relative tree the export used to ship.
      source: Source-checkout-relative tree that now holds it.

    """

    public: str

    source: str


@dataclass(frozen=True, slots=True, kw_only=True)
class FileSelection:
    """Include and exclude patterns relative to the source root.

    Keeping file selection root-relative makes config reusable when the source
    checkout location changes between local runs and GitHub Actions.
    """

    include: tuple[str, ...]

    exclude: tuple[str, ...]

    moves: tuple[FileMove, ...] = ()

    copy: tuple[FileCopy, ...] = ()

    write: tuple[FileWrite, ...] = ()

    relocated: tuple[FileRelocation, ...] = ()

    use_default_python_excludes: bool = False

    # Repo-relative ``pyproject.toml`` the package keeps in the source checkout. The
    # export's root ``pyproject.toml`` is this file merged over ``pyproject_base``
    # (``copybarista.pyproject``), and import writes a public edit back into it.
    # Empty ships no rendered ``pyproject.toml``.
    pyproject: str = ""

    # Repo-relative ``pyproject.toml`` holding what every package shares.
    pyproject_base: str = ""

    # Ordered ``(before, after)`` text replaced in the base before the merge.
    pyproject_replace: tuple[tuple[str, str], ...] = ()

    def effective_exclude(self) -> tuple[str, ...]:
        """Return exclude patterns with default Python artifacts prepended.

        Returns:
          result: The tuple[str, ...].

        """
        if not self.use_default_python_excludes:
            return self.exclude
        return DEFAULT_PYTHON_EXCLUDES + self.exclude


@dataclass(frozen=True, slots=True, kw_only=True)
class ForbiddenTextRule:
    """Regex rule for text that must not appear in exported files."""

    id: str

    pattern: str

    paths: tuple[str, ...] = ("**",)

    exclude: tuple[str, ...] = ()

    message: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class ForbiddenPathRule:
    """Glob rule for paths that must not appear in an exported tree."""

    id: str

    paths: tuple[str, ...]

    message: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class LeakCheck:
    """Policy checks that run against the transformed export tree."""

    forbidden_text: tuple[ForbiddenTextRule, ...] = ()

    forbidden_path: tuple[ForbiddenPathRule, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class Transform:
    """A supported file transform.

    Transforms are intentionally closed and config-backed. That keeps export
    manifests auditable and lets import verification know which public changes
    can be reversed safely.
    """

    id: str

    type: TransformType

    path: str

    before: str = ""

    after: str = ""

    reverse_before: str = ""

    reverse_after: str = ""

    start: str = ""

    end: str = ""

    # TOML key "else"; strip_block keeps and uncomments this branch.
    else_marker: str = ""

    inclusive: bool = True

    required: bool = True

    # When False, the transform is forward-only: it is applied on export but
    # skipped during reverse import. Use for transforms whose reverse is
    # inherently ambiguous (e.g. a home-directory prefix rewritten to ``.``,
    # where ``.`` is ubiquitous and cannot be uniquely mapped back). Mirrors
    # Copybara's ``core.transform([...], reversal=[])`` (a declared no-op
    # reversal).
    reversible: bool = True

    # Ordered ``(name, regex)`` interpolation bindings for ``replace``. When set,
    # ``before``/``after`` are templates: literal text matches verbatim and
    # ``${name}`` matches/re-emits the named group. The same machinery runs
    # forward and reverse (reverse swaps before/after), so a boundary anchor
    # declared in a group applies symmetrically -- the mechanism Copybara's
    # ``core.replace(regex_groups=...)`` uses to make a non-injective token
    # rewrite (a long internal namespace <-> a short public package name)
    # reversible without corrupting identifier substrings (``pkg_state``) or
    # dotfiles (``.pkg``).
    regex_groups: tuple[tuple[str, str], ...] = ()

    # ``before``/``after`` are module paths, one of them dotted, and the rule
    # covers every import spelling of them (``template.compile_module_replace``):
    # the dotted token AND ``from parent import leaf``. Replaces the per-leaf twin
    # rules configs used to carry for each vendored module. A bare side names a
    # sibling that ships under its own name, and its reverse rewrites only the
    # spellings that resolve that package, never a word that contains it.
    module: bool = False

    destination: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkflowConfig:
    """Complete Copybarista workflow config.

    A workflow is the typed boundary between config parsing and execution.
    Native TOML and supported `copy.bara.sky` inputs both normalize to this
    model before staging, export, or import code runs.
    """

    name: str

    mode: str

    source_root: str

    files: FileSelection

    transforms: tuple[Transform, ...]

    folder: FolderDestination

    git: GitDestination

    leak_check: LeakCheck = LeakCheck()

    globstar: Globstar = "one_or_more"


def reverse_move_transforms(
    *,
    public_path: str,
    transforms: tuple[Transform, ...],
) -> str:
    """Map a post-move public path back to the pre-move staged path.

    Args:
      public_path: Path relative to the exported tree.
      transforms: Workflow transforms; only ``move`` entries apply.

    Returns:
      staged_path: Path before any ``move`` transform ran.

    """
    path = PurePosixPath(public_path)
    for transform in reversed(transforms):
        if transform.type != "move":
            continue
        destination = PurePosixPath(transform.destination)
        if path == destination:
            path = PurePosixPath(transform.path)
        elif path.is_relative_to(destination):
            path = PurePosixPath(transform.path) / path.relative_to(destination)
    return path.as_posix()


# Applies each move in REVERSE order, inverting each: a public path under a move's
# ``destination`` is rewritten back to its ``path``-space. Reports whether any move
# matched, so the caller can distinguish a path the selection placed (return the
# reversed source-relative path) from an identity path no move touched (leave it alone).
# Exact inverse of ``workflow.MoveSequence.destination_path``: the config parser
# enforces injectivity at load (``_validate_moves_injective``), so the reverse-order
# first match is unambiguous for every admitted sequence.
def reverse_file_moves(
    public_path: str,
    moves: tuple[FileMove, ...],
) -> tuple[str, bool]:
    """Invert the ordered ``files.moves`` placement for one public path.

    Args:
      public_path: Path relative to the exported tree.
      moves: Ordered ``files.moves`` sequence.

    Returns:
      source_path: Source-root-relative path when ``moved``, else ``public_path``.
      moved: Whether any move placed ``public_path``.

    """
    path = public_path
    moved = False
    for move in reversed(moves):
        relocated = reverse_relocation(
            path,
            source=move.path,
            destination=move.destination,
        )
        if relocated is not None:
            path = relocated
            moved = True
    return path, moved


# Inverse of ``workflow._relocate_path``: a path equal to ``destination`` or under
# ``destination/`` is rewritten back under ``source``; a path matching neither returns
# ``None`` to signal the move did not place it.
def reverse_relocation(path: str, *, source: str, destination: str) -> str | None:
    """Return ``path`` reversed from ``destination``-space to ``source``-space.

    Args:
      path: Path in ``destination``-space.
      source: Move source prefix; ``""`` is the whole tree.
      destination: Move destination prefix.

    Returns:
      source_path: Reversed path, or ``None`` when the move did not place ``path``.

    """
    if path == destination:
        return source
    prefix = f"{destination}/"
    if path.startswith(prefix):
        suffix = path.removeprefix(prefix)
        return f"{source}/{suffix}" if source else suffix
    return None


def load_config(path: Path, *, workflow_name: str = "export") -> WorkflowConfig:
    """Load a Copybarista TOML or supported `copy.bara.sky` config.

    Args:
      path: Config file path.
      workflow_name: Workflow to load when `path` is a `copy.bara.sky` file.

    Returns:
      config: Validated workflow config.

    Raises:
      ConfigError: If the config is malformed or unsupported.

    """
    if path.name == "copy.bara.sky" or path.suffix == ".sky":
        load_copy_bara_sky_config = cast(
            _SkyConfigLoader,
            import_module("copybarista.copy_bara_sky").load_copy_bara_sky_config,
        )
        return load_copy_bara_sky_config(path, workflow_name=workflow_name)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as err:
        raise ConfigError(f"Cannot read config: {path}") from err
    except tomllib.TOMLDecodeError as err:
        raise ConfigError(f"Invalid TOML in config: {path}") from err
    return parse_config(raw)


def parse_config(raw: dict[str, object]) -> WorkflowConfig:
    """Parse a raw TOML dictionary into a workflow config.

    Args:
      raw: Parsed TOML data.

    Returns:
      config: Validated workflow config.

    Raises:
      ConfigError: If the config is malformed or unsupported.

    """
    _check_keys(
        raw,
        {"workflow", "files", "destination", "transform", "leak_check"},
        "config",
    )
    workflow = _table(raw, "workflow")
    _check_keys(workflow, {"name", "mode", "source_root", "globstar"}, "workflow")
    mode = _string(workflow, "mode", default="squash")
    if mode != "squash":
        raise ConfigError("Only workflow.mode = 'squash' is supported")
    source_root = _relative_path(_string(workflow, "source_root"), "source_root")
    name = _string(workflow, "name", default="default")
    globstar = _globstar(_string(workflow, "globstar", default="one_or_more"))

    files = _table(raw, "files")
    _check_keys(
        files,
        {
            "include",
            "exclude",
            "moves",
            "copy",
            "write",
            "relocated",
            "use_default_python_excludes",
            "pyproject",
        },
        "files",
    )
    moves = tuple(
        _parse_file_move(idx=idx, raw_move=entry)
        for idx, entry in enumerate(_list(files, "moves"), start=1)
    )
    _validate_moves_injective(moves)
    pyproject, pyproject_base, pyproject_replace = (
        _parse_pyproject(_table(files, "pyproject"))
        if "pyproject" in files
        else ("", "", ())
    )
    selection = FileSelection(
        include=tuple(
            _glob_list(
                _string_list(files, "include", default=("**",)),
                "files.include",
            ),
        ),
        exclude=tuple(
            _glob_list(_string_list(files, "exclude", default=()), "files.exclude"),
        ),
        moves=moves,
        copy=tuple(
            _parse_file_copy(idx=idx, raw_copy=entry)
            for idx, entry in enumerate(_list(files, "copy"), start=1)
        ),
        use_default_python_excludes=_bool(
            files,
            "use_default_python_excludes",
            default=False,
        ),
        write=tuple(
            _parse_file_write(idx=idx, raw_write=entry)
            for idx, entry in enumerate(_list(files, "write"), start=1)
        ),
        relocated=tuple(
            _parse_file_relocation(idx=idx, raw_relocation=entry)
            for idx, entry in enumerate(_list(files, "relocated"), start=1)
        ),
        pyproject=pyproject,
        pyproject_base=pyproject_base,
        pyproject_replace=pyproject_replace,
    )

    transforms = tuple(
        _parse_transform(idx=idx, raw_transform=entry)
        for idx, entry in enumerate(_list(raw, "transform"), start=1)
    )

    destination = _table(raw, "destination", default={})
    _check_keys(destination, {"folder", "git"}, "destination")
    folder = _parse_folder(destination)
    git = _parse_git(destination)
    return WorkflowConfig(
        name=name,
        mode=mode,
        source_root=source_root,
        files=selection,
        transforms=transforms,
        folder=folder,
        git=git,
        leak_check=_parse_leak_check(raw),
        globstar=globstar,
    )


def workflow_to_toml(config: WorkflowConfig) -> str:
    """Serialize a workflow config to Copybarista TOML.

    This is used by `copy.bara.sky` translation so users can inspect the native
    config that the execution engine receives.

    Args:
      config: Workflow config to serialize.

    Returns:
      toml: Native Copybarista TOML text.

    """
    lines = [
        "[workflow]",
        f"name = {_toml_string(config.name)}",
        f"mode = {_toml_string(config.mode)}",
        f"source_root = {_toml_string(config.source_root)}",
    ]
    if config.globstar != "one_or_more":
        lines.append(f"globstar = {_toml_string(config.globstar)}")
    lines.extend(
        [
            "",
            "[destination.folder]",
            f"path = {_toml_string(config.folder.path)}",
            "",
            "[destination.git]",
            f"url = {_toml_string(config.git.url)}",
            f"branch = {_toml_string(config.git.branch)}",
        ],
    )
    if config.git.committer_name:
        lines.append(f"committer_name = {_toml_string(config.git.committer_name)}")
    if config.git.committer_email:
        lines.append(f"committer_email = {_toml_string(config.git.committer_email)}")
    lines.extend(
        [
            "",
            "[files]",
            f"include = {_toml_list(config.files.include)}",
            f"exclude = {_toml_list(config.files.exclude)}",
        ],
    )
    if config.files.use_default_python_excludes:
        lines.append("use_default_python_excludes = true")
    for file_move in config.files.moves:
        lines.extend(["", "[[files.moves]]"])
        lines.append(f"path = {_toml_string(file_move.path)}")
        lines.append(f"destination = {_toml_string(file_move.destination)}")
    for file_copy in config.files.copy:
        lines.extend(["", "[[files.copy]]"])
        lines.append(f"source = {_toml_string(file_copy.source)}")
        lines.append(f"destination = {_toml_string(file_copy.destination)}")
        if file_copy.include != ("**",):
            lines.append(f"include = {_toml_list(file_copy.include)}")
        if file_copy.exclude:
            lines.append(f"exclude = {_toml_list(file_copy.exclude)}")
        if file_copy.use_default_python_excludes:
            lines.append("use_default_python_excludes = true")
    for file_write in config.files.write:
        lines.extend(["", "[[files.write]]"])
        lines.append(f"path = {_toml_string(file_write.path)}")
        lines.append(f"content = {_toml_string(file_write.content)}")
    if config.files.pyproject:
        lines.extend(["", "[files.pyproject]"])
        lines.append(f"project = {_toml_string(config.files.pyproject)}")
        lines.append(f"base = {_toml_string(config.files.pyproject_base)}")
        if config.files.pyproject_replace:
            lines.extend(["", "[files.pyproject.replace]"])
            lines.extend(
                f"{_toml_string(before)} = {_toml_string(after)}"
                for before, after in config.files.pyproject_replace
            )
    for relocation in config.files.relocated:
        lines.extend(["", "[[files.relocated]]"])
        lines.append(f"public = {_toml_string(relocation.public)}")
        lines.append(f"source = {_toml_string(relocation.source)}")
    if config.leak_check.forbidden_path or config.leak_check.forbidden_text:
        lines.extend(["", "[leak_check]"])
    for rule in config.leak_check.forbidden_path:
        lines.extend(["", "[[leak_check.forbidden_path]]"])
        lines.append(f"id = {_toml_string(rule.id)}")
        lines.append(f"paths = {_toml_list(rule.paths)}")
        if rule.message:
            lines.append(f"message = {_toml_string(rule.message)}")
    for rule in config.leak_check.forbidden_text:
        lines.extend(["", "[[leak_check.forbidden_text]]"])
        lines.append(f"id = {_toml_string(rule.id)}")
        lines.append(f"pattern = {_toml_string(rule.pattern)}")
        if rule.paths != ("**",):
            lines.append(f"paths = {_toml_list(rule.paths)}")
        if rule.exclude:
            lines.append(f"exclude = {_toml_list(rule.exclude)}")
        if rule.message:
            lines.append(f"message = {_toml_string(rule.message)}")
    for transform in config.transforms:
        lines.extend(["", "[[transform]]"])
        lines.append(f"type = {_toml_string(transform.type)}")
        lines.append(f"path = {_toml_string(transform.path)}")
        if transform.id:
            lines.append(f"id = {_toml_string(transform.id)}")
        if not transform.required:
            lines.append("required = false")
        if transform.type == "replace":
            lines.append(f"before = {_toml_string(transform.before)}")
            lines.append(f"after = {_toml_string(transform.after)}")
            if transform.reverse_before or transform.reverse_after:
                lines.append(
                    f"reverse_before = {_toml_string(transform.reverse_before)}",
                )
                lines.append(f"reverse_after = {_toml_string(transform.reverse_after)}")
            if not transform.reversible:
                lines.append("reversible = false")
            if transform.regex_groups:
                rendered = ", ".join(
                    f"{name} = {_toml_string(pattern)}"
                    for name, pattern in transform.regex_groups
                )
                lines.append(f"regex_groups = {{ {rendered} }}")
            if transform.module:
                lines.append("module = true")
        elif transform.type == "move":
            lines.append(f"destination = {_toml_string(transform.destination)}")
        elif transform.type == "strip_block":
            lines.append(f"start = {_toml_string(transform.start)}")
            lines.append(f"end = {_toml_string(transform.end)}")
            if transform.else_marker:
                lines.append(f"else = {_toml_string(transform.else_marker)}")
            lines.append(f"inclusive = {'true' if transform.inclusive else 'false'}")
        elif transform.type == "internal_lines":
            lines.append(f"start = {_toml_string(transform.start)}")
        elif transform.type == "uncomment":
            lines.append(f"start = {_toml_string(transform.start)}")
            if transform.end:
                lines.append(f"end = {_toml_string(transform.end)}")
    return "\n".join(lines) + "\n"


def _parse_leak_check(raw: dict[str, object]) -> LeakCheck:
    """Parse optional transformed-tree leak-check policy."""
    policy = _table(raw, "leak_check", default={})
    _check_keys(policy, {"forbidden_text", "forbidden_path"}, "leak_check")
    return LeakCheck(
        forbidden_text=tuple(
            _parse_forbidden_text_rule(idx=idx, raw_rule=entry)
            for idx, entry in enumerate(_list(policy, "forbidden_text"), start=1)
        ),
        forbidden_path=tuple(
            _parse_forbidden_path_rule(idx=idx, raw_rule=entry)
            for idx, entry in enumerate(_list(policy, "forbidden_path"), start=1)
        ),
    )


def _parse_forbidden_text_rule(idx: int, raw_rule: object) -> ForbiddenTextRule:
    """Parse one `[[leak_check.forbidden_text]]` rule."""
    if not isinstance(raw_rule, dict):
        raise ConfigError("Each leak_check.forbidden_text entry must be a table")
    raw_rule = cast(dict[str, object], raw_rule)
    _check_keys(
        raw_rule,
        {"id", "pattern", "paths", "exclude", "message"},
        f"leak_check.forbidden_text[{idx}]",
    )
    pattern = _string(raw_rule, "pattern")
    if not pattern:
        raise ConfigError("leak_check.forbidden_text pattern must be non-empty")
    try:
        re.compile(pattern)
    except re.error as err:
        raise ConfigError(
            f"Invalid leak_check.forbidden_text regex: {pattern}",
        ) from err
    return ForbiddenTextRule(
        id=_string(raw_rule, "id", default=f"forbidden-text-{idx}"),
        pattern=pattern,
        paths=tuple(
            _glob_list(
                _string_list(raw_rule, "paths", default=("**",)),
                "leak_check.forbidden_text.paths",
            ),
        ),
        exclude=tuple(
            _glob_list(
                _string_list(raw_rule, "exclude", default=()),
                "leak_check.forbidden_text.exclude",
            ),
        ),
        message=_string(raw_rule, "message", default=""),
    )


def _parse_forbidden_path_rule(idx: int, raw_rule: object) -> ForbiddenPathRule:
    """Parse one `[[leak_check.forbidden_path]]` rule."""
    if not isinstance(raw_rule, dict):
        raise ConfigError("Each leak_check.forbidden_path entry must be a table")
    raw_rule = cast(dict[str, object], raw_rule)
    _check_keys(
        raw_rule,
        {"id", "paths", "message"},
        f"leak_check.forbidden_path[{idx}]",
    )
    paths = tuple(
        _glob_list(
            _string_list(raw_rule, "paths", default=()),
            "leak_check.forbidden_path.paths",
        ),
    )
    if not paths:
        raise ConfigError("leak_check.forbidden_path paths must be non-empty")
    return ForbiddenPathRule(
        id=_string(raw_rule, "id", default=f"forbidden-path-{idx}"),
        paths=paths,
        message=_string(raw_rule, "message", default=""),
    )


def _parse_file_copy(idx: int, raw_copy: object) -> FileCopy:
    """Parse one `[[files.copy]]` table into an assembly copy config."""
    if not isinstance(raw_copy, dict):
        raise ConfigError("Each files.copy entry must be a table")
    raw_copy = cast(dict[str, object], raw_copy)
    _check_keys(
        raw_copy,
        {"source", "destination", "include", "exclude", "use_default_python_excludes"},
        f"files.copy[{idx}]",
    )
    source = _relative_path(_string(raw_copy, "source"), "files.copy.source")
    destination = _relative_path(
        _string(raw_copy, "destination"),
        "files.copy.destination",
    )
    if not source:
        raise ConfigError("files.copy source must be non-empty")
    if not destination:
        raise ConfigError("files.copy destination must be non-empty")
    return FileCopy(
        source=source,
        destination=destination,
        include=tuple(
            _glob_list(
                _string_list(raw_copy, "include", default=("**",)),
                "files.copy.include",
            ),
        ),
        exclude=tuple(
            _glob_list(
                _string_list(raw_copy, "exclude", default=()),
                "files.copy.exclude",
            ),
        ),
        use_default_python_excludes=_bool(
            raw_copy,
            "use_default_python_excludes",
            default=False,
        ),
    )


def _parse_pyproject(
    raw: dict[str, object],
) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    """Parse ``[files.pyproject]`` into its project path, base path, and replacements."""
    _check_keys(raw, {"project", "base", "replace"}, "files.pyproject")
    paths: list[str] = []
    for key in ("project", "base"):
        path = _relative_path(_string(raw, key, default=""), f"files.pyproject.{key}")
        if not path:
            raise ConfigError(f"files.pyproject needs a non-empty {key}")
        # Staging and import withhold the project file by comparing paths as strings,
        # so one spelling (``./x``, ``a//x`` and ``a/./x`` are all ``a/x``) must reach
        # them.
        paths.append(PurePosixPath(path).as_posix())
    replacements = _table(raw, "replace", default={})
    return (
        paths[0],
        paths[1],
        tuple((before, _string(replacements, before)) for before in replacements),
    )


def _parse_file_relocation(idx: int, raw_relocation: object) -> FileRelocation:
    """Parse one `[[files.relocated]]` table into an import-only path map."""
    if not isinstance(raw_relocation, dict):
        raise ConfigError("Each files.relocated entry must be a table")
    raw_relocation = cast(dict[str, object], raw_relocation)
    label = f"files.relocated[{idx}]"
    _check_keys(raw_relocation, {"public", "source"}, label)
    public = _relative_path(_string(raw_relocation, "public", default=""), label)
    source = _relative_path(_string(raw_relocation, "source", default=""), label)
    if not public or not source:
        raise ConfigError(f"{label} needs a non-empty public and source")
    return FileRelocation(public=public, source=source)


def _parse_file_move(idx: int, raw_move: object) -> FileMove:
    """Parse one `[[files.moves]]` table into an ordered placement move."""
    if not isinstance(raw_move, dict):
        raise ConfigError("Each files.moves entry must be a table")
    raw_move = cast(dict[str, object], raw_move)
    _check_keys(raw_move, {"path", "destination"}, f"files.moves[{idx}]")
    destination = _string(raw_move, "destination", default="")
    if not destination:
        # An empty destination flattens ``path`` to the root, which the import
        # reverse cannot re-prefix, so the move is not invertible. Mirror the
        # ``move`` transform's non-empty destination requirement. The whole-tree
        # package move uses ``path = ""`` but always a non-empty destination.
        raise ConfigError("files.moves destination must be non-empty")
    path = _relative_path(_string(raw_move, "path", default=""), "files.moves.path")
    destination = _relative_path(destination, "files.moves.destination")
    if path == destination:
        # A move whose path equals its destination relocates nothing: forward is
        # a no-op, but the reverse reports moved=True for it, mis-routing root
        # ownership on import. Reject rather than admit a no-op the reverse lies
        # about.
        raise ConfigError(
            f"files.moves[{idx}] path and destination are equal ({path!r});"
            " a move that relocates nothing is not allowed",
        )
    return FileMove(path=path, destination=destination)


# ``reverse_file_moves`` inverts the sequence by reverse-order first match, so it is an
# exact inverse only when the forward map is injective. Two moves to one destination
# merge distinct source subtrees whose disjoint filenames slip past the export-time
# collision guard (which checks per-file staging paths, not merged trees), then reverse-
# map ambiguously. Enforce injectivity at the trust boundary so the reverse is total by
# construction.
def _validate_moves_injective(moves: tuple[FileMove, ...]) -> None:
    """Reject a move sequence two entries of which share a destination."""
    seen: dict[str, str] = {}
    for move in moves:
        prior = seen.get(move.destination)
        if prior is not None:
            raise ConfigError(
                f"files.moves destination {move.destination!r} is claimed by two"
                f" moves ({prior!r} and {move.path!r}); a non-injective move"
                " sequence cannot be reversed on import",
            )
        seen[move.destination] = move.path


def _parse_file_write(idx: int, raw_write: object) -> FileWrite:
    """Parse one `[[files.write]]` table into a generated file config."""
    if not isinstance(raw_write, dict):
        raise ConfigError("Each files.write entry must be a table")
    raw_write = cast(dict[str, object], raw_write)
    _check_keys(raw_write, {"path", "content"}, f"files.write[{idx}]")
    path = _relative_path(_string(raw_write, "path"), "files.write.path")
    if not path:
        raise ConfigError("files.write path must be non-empty")
    return FileWrite(path=path, content=_string(raw_write, "content"))


# Each entry binds an interpolation name to a regex string. Insertion order is preserved
# so serialization round-trips. Each pattern is compiled to fail fast on invalid regex.
def _parse_regex_groups(
    raw_transform: dict[str, object],
) -> tuple[tuple[str, str], ...]:
    """Parse the optional ``regex_groups`` inline table for a replace transform."""
    raw = raw_transform.get("regex_groups", {})
    if not isinstance(raw, dict):
        raise ConfigError("replace regex_groups must be a table")
    raw = cast(dict[str, object], raw)
    groups: list[tuple[str, str]] = []
    for name, pattern in raw.items():
        if not isinstance(pattern, str):
            raise ConfigError(f"replace regex_groups.{name} must be a string")
        try:
            re.compile(pattern)
        except re.error as err:
            raise ConfigError(
                f"replace regex_groups.{name} is not valid regex: {pattern}",
            ) from err
        groups.append((name, pattern))
    return tuple(groups)


def _parse_transform(idx: int, raw_transform: object) -> Transform:
    """Parse one `[[transform]]` table into a typed transform config."""
    if not isinstance(raw_transform, dict):
        raise ConfigError("Each transform entry must be a table")
    raw_transform = cast(dict[str, object], raw_transform)
    _check_keys(
        raw_transform,
        {
            "id",
            "type",
            "path",
            "required",
            "reversible",
            "regex_groups",
            "module",
            "before",
            "after",
            "reverse_before",
            "reverse_after",
            "start",
            "end",
            "else",
            "inclusive",
            "destination",
        },
        f"transform[{idx}]",
    )
    ttype = _string(raw_transform, "type")
    if ttype not in (
        "replace",
        "ruff_format",
        "biome_format",
        "strip_block",
        "move",
        "internal_lines",
        "uncomment",
    ):
        raise ConfigError(f"Unsupported transform type: {ttype}")
    path = _glob_path(_relative_path(_string(raw_transform, "path"), "transform.path"))
    transform_id = _string(raw_transform, "id", default=f"{idx}:{ttype}:{path}")
    required = _bool(raw_transform, "required", default=True)
    if ttype == "replace":
        _check_keys(
            raw_transform,
            {
                "id",
                "type",
                "path",
                "required",
                "reversible",
                "regex_groups",
                "module",
                "before",
                "after",
                "reverse_before",
                "reverse_after",
            },
            f"transform[{idx}]",
        )
        before = _string(raw_transform, "before")
        if not before:
            raise ConfigError("replace before must be non-empty")
        reverse_before = _string(raw_transform, "reverse_before", default="")
        reverse_after = _string(raw_transform, "reverse_after", default="")
        if bool(reverse_before) != bool(reverse_after):
            raise ConfigError(
                "replace reverse_before and reverse_after must be set together",
            )
        if "reverse_before" in raw_transform and not reverse_before:
            raise ConfigError("replace reverse_before must be non-empty")
        regex_groups = _parse_regex_groups(raw_transform)
        if regex_groups and (reverse_before or reverse_after):
            raise ConfigError(
                "replace regex_groups and reverse_before/reverse_after are "
                "mutually exclusive",
            )
        after = _string(raw_transform, "after")
        module = _bool(raw_transform, "module", default=False)
        if module and (regex_groups or reverse_before):
            raise ConfigError(
                "replace module = true derives its own patterns; it excludes "
                "regex_groups and reverse_before/reverse_after",
            )
        # Run the interpolation cross-checks (undefined names, unused groups,
        # ``after`` referencing a group absent from ``before``) at parse, not
        # deferred to export/import. Every other replace field is validated here;
        # without this, ``validate`` reports success on a config that hard-fails
        # mid-export. ``compile_replace`` is the single source of those checks.
        if module:
            compile_module_replace(before=before, after=after)
        else:
            compile_replace(before=before, after=after, regex_groups=regex_groups)
        reversible = _bool(raw_transform, "reversible", default=True)
        # Import replays a replace with before/after swapped
        # (``import_request._ReverseMatcher``), so a reversible transform must
        # compile in BOTH directions. Checking only the forward one let an
        # ``after`` that drops an interpolated group parse clean and raise a raw
        # ConfigError mid-import, outside the importer's error contract.
        if reversible and regex_groups:
            try:
                compile_replace(before=after, after=before, regex_groups=regex_groups)
            except ConfigError as err:
                raise ConfigError(
                    f"replace is not reversible: {err}. Set reversible = false "
                    "to declare it forward-only.",
                ) from err
        return Transform(
            id=transform_id,
            type="replace",
            path=path,
            before=before,
            after=after,
            reverse_before=reverse_before,
            reverse_after=reverse_after,
            required=required,
            reversible=reversible,
            regex_groups=regex_groups,
            module=module,
        )
    if ttype == "move":
        _check_keys(
            raw_transform,
            {"id", "type", "path", "destination", "required"},
            f"transform[{idx}]",
        )
        if _has_glob_syntax(path):
            raise ConfigError("move path must be an exact file or directory")
        dest = _string(raw_transform, "destination", default="")
        if not dest:
            raise ConfigError("move destination must be non-empty")
        dest = _relative_path(dest, "transform.destination")
        return Transform(
            id=transform_id,
            type="move",
            path=path,
            destination=dest,
            required=required,
        )
    if ttype in ("ruff_format", "biome_format"):
        _check_keys(
            raw_transform,
            {"id", "type", "path", "required"},
            f"transform[{idx}]",
        )
        if _has_glob_syntax(path):
            raise ConfigError(f"{ttype} path must be an exact file or directory")
        return Transform(
            id=transform_id,
            type="biome_format" if ttype == "biome_format" else "ruff_format",
            path=path,
            required=required,
        )
    if ttype == "internal_lines":
        _check_keys(
            raw_transform,
            {"id", "type", "path", "required", "start"},
            f"transform[{idx}]",
        )
        start = _string(raw_transform, "start")
        if not start:
            raise ConfigError("internal_lines start marker must be non-empty")
        return Transform(
            id=transform_id,
            type="internal_lines",
            path=path,
            start=start,
            required=required,
        )
    if ttype == "uncomment":
        _check_keys(
            raw_transform,
            {"id", "type", "path", "required", "start", "end"},
            f"transform[{idx}]",
        )
        start = _string(raw_transform, "start")
        if not start:
            raise ConfigError("uncomment start marker must be non-empty")
        end = _string(raw_transform, "end", default="")
        return Transform(
            id=transform_id,
            type="uncomment",
            path=path,
            start=start,
            end=end,
            required=required,
        )
    _check_keys(
        raw_transform,
        {"id", "type", "path", "required", "start", "end", "else", "inclusive"},
        f"transform[{idx}]",
    )
    start = _string(raw_transform, "start")
    end = _string(raw_transform, "end")
    if not start or not end:
        raise ConfigError("strip_block start and end markers must be non-empty")
    else_marker = _string(raw_transform, "else", default="")
    return Transform(
        id=transform_id,
        type="strip_block",
        path=path,
        start=start,
        end=end,
        else_marker=else_marker,
        inclusive=_bool(raw_transform, "inclusive", default=True),
        required=required,
    )


def _parse_folder(destination: dict[str, object]) -> FolderDestination:
    """Parse the optional `destination.folder` table."""
    raw = _dict_value(destination, "folder", default={})
    if raw is None:
        raise ConfigError("destination.folder must be a table")
    _check_keys(raw, {"path"}, "destination.folder")
    return FolderDestination(path=_string(raw, "path", default=""))


def _parse_git(destination: dict[str, object]) -> GitDestination:
    """Parse the optional `destination.git` table."""
    raw = _dict_value(destination, "git", default={})
    if raw is None:
        raise ConfigError("destination.git must be a table")
    _check_keys(
        raw,
        {"url", "branch", "committer_name", "committer_email"},
        "destination.git",
    )
    return GitDestination(
        url=_string(raw, "url", default=""),
        branch=_string(raw, "branch", default=DEFAULT_GIT_BRANCH),
        committer_name=_string(raw, "committer_name", default=""),
        committer_email=_string(raw, "committer_email", default=""),
    )


def _relative_path(value: str, field: str) -> str:
    """Validate and normalize a config path that must stay relative."""
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ConfigError(f"{field} must be a relative path without '..'")
    return value.strip("/")


def _glob_path(value: str) -> str:
    """Validate a transform path glob using Copybarista's supported subset."""
    try:
        return validate_pattern(value)
    except GlobError as err:
        raise ConfigError(str(err)) from err


def _globstar(value: str) -> Globstar:
    """Validate the workflow ``globstar`` setting."""
    if value == "zero_or_more":
        return "zero_or_more"
    if value == "one_or_more":
        return "one_or_more"
    raise ConfigError(
        f"workflow.globstar must be 'zero_or_more' or 'one_or_more', got {value!r}",
    )


def _has_glob_syntax(path: str) -> bool:
    """Return whether a path uses supported glob metacharacters."""
    return any(char in path for char in "*?[]{}\\")


def _glob_list(values: list[str], field: str) -> list[str]:
    """Validate file selection glob lists using Copybarista's subset."""
    try:
        return [validate_pattern(value) for value in values]
    except GlobError as err:
        raise ConfigError(f"{field}: {err}") from err


def _check_keys(data: dict[str, object], allowed: set[str], context: str) -> None:
    """Reject keys that would otherwise be silently ignored."""
    unknown = sorted(set(data) - allowed)
    if unknown:
        names = ", ".join(unknown)
        raise ConfigError(f"Unsupported key(s) in {context}: {names}")


def _table(
    data: dict[str, object],
    key: str,
    default: dict[str, object] | None = None,
) -> dict[str, object]:
    """Read a required or defaulted TOML table."""
    value = data.get(key, default)
    if not isinstance(value, dict):
        raise ConfigError(f"{key} must be a table")
    return cast(dict[str, object], value)


def _list(data: dict[str, object], key: str) -> list[object]:
    """Read a TOML list as untyped items for later validation."""
    value = data.get(key, [])
    if not isinstance(value, list):
        raise ConfigError(f"{key} must be a list")
    return cast(list[object], value)


def _dict_value(
    data: dict[str, object],
    key: str,
    default: dict[str, object],
) -> dict[str, object] | None:
    """Read an optional nested TOML table, returning None on type mismatch."""
    value = data.get(key, default)
    if not isinstance(value, dict):
        return None
    return cast(dict[str, object], value)


def _string(data: dict[str, object], key: str, default: str | None = None) -> str:
    """Read a TOML string value."""
    value = data.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"{key} must be a string")
    return value


def _string_list(
    data: dict[str, object],
    key: str,
    default: tuple[str, ...],
) -> list[str]:
    """Read a TOML list whose items must all be strings."""
    value = data.get(key, list(default))
    if not isinstance(value, list):
        raise ConfigError(f"{key} must be a list of strings")
    items = cast(list[object], value)
    strings = [item for item in items if isinstance(item, str)]
    if len(strings) != len(items):
        raise ConfigError(f"{key} must be a list of strings")
    return strings


def _bool(data: dict[str, object], key: str, default: bool) -> bool:
    """Read a TOML boolean value."""
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{key} must be a boolean")
    return value


def _toml_string(value: str) -> str:
    """Serialize one string as a TOML basic string."""
    return json.dumps(value)


def _toml_list(values: tuple[str, ...]) -> str:
    """Serialize a string tuple as a single-line TOML list."""
    return "[" + ", ".join(_toml_string(value) for value in values) + "]"


class _SkyConfigLoader(Protocol):
    """Deferred loader for `copy.bara.sky` configs.

    `copy_bara_sky` imports config models, so `load_config` imports it lazily to
    keep the native TOML path free of circular imports and unnecessary startup
    work.
    """

    def __call__(self, path: Path, *, workflow_name: str = "export") -> WorkflowConfig:
        """Load the requested workflow from a `copy.bara.sky` config file."""
        ...
