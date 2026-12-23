"""Workflow staging for repository exports.

The runner resolves the configured source root, copies the selected files into
an isolated staging directory, applies text transforms, and returns both the
staged tree and manifest data. Destination publishers consume this output
without re-reading the source checkout. In a git checkout only the files git
would commit are selectable, so a local export matches one from a clean clone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol

import shutil
import stat
import time

from copybarista.commands import CommandRunner, resolve_executable
from copybarista.config import FileMove, FileSelection, FileWrite, WorkflowConfig
from copybarista.delta_render import DeltaError
from copybarista.errors import ExportError
from copybarista.globs import GlobSet
from copybarista.leak_check import enforce_leak_check
from copybarista.manifest import ManifestEntry, TransformReport, file_entry
from copybarista.pyproject import PyprojectSource
from copybarista.transforms import apply_transforms


class PhaseRecorder(Protocol):
    """Receives elapsed seconds for benchmarkable workflow phases."""

    def __call__(self, phase: str, elapsed_sec: float) -> None:
        """Record one named phase."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class StagedTree:
    """A transformed tree plus manifest metadata for destination publishing."""

    root: Path

    files: tuple[ManifestEntry, ...]

    transforms: tuple[TransformReport, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class _StagedFile:
    """Source and destination pair for files copied into staging."""

    source: str

    destination: str


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkflowRunner:
    """Prepare the transformed staged tree for one workflow run."""

    config: WorkflowConfig

    source_ref: Path

    commands: CommandRunner = field(default_factory=CommandRunner)

    def stage(
        self,
        staging: Path,
        record_phase: PhaseRecorder | None = None,
    ) -> StagedTree:
        """Copy selected source files to staging and apply transforms.

        Args:
          staging: Empty directory that will receive the transformed tree.
          record_phase: Optional benchmark hook for internal phase timings.

        Returns:
          staged_tree: Transformed staged tree and manifest data.

        Raises:
          ExportError: If source selection or staging fails.

        """
        source_ref = self.source_ref.resolve()
        source_root = (self.source_ref / self.config.source_root).resolve()
        if not source_root.is_relative_to(source_ref):
            raise ExportError(f"Source root escapes source checkout: {source_root}")
        if not source_root.is_dir():
            raise ExportError(f"Source root does not exist: {source_root}")
        staging.mkdir(parents=True, exist_ok=True)
        versioned = _versioned_files(source_ref, commands=self.commands)
        entries = [
            *_copy_selected(
                source_root=source_root,
                versioned=versioned,
                staging=staging,
                matcher=GlobSet(
                    include=self.config.files.include,
                    exclude=self.config.files.effective_exclude(),
                    globstar=self.config.globstar,
                ),
                prefixer=MoveSequence(moves=self.config.files.moves),
                source_prefix=self.config.source_root,
                withheld=self.config.files.pyproject,
                record_phase=record_phase,
            ),
        ]
        for file_copy in self.config.files.copy:
            entries.extend(
                _copy_additional(
                    source_ref=source_ref,
                    versioned=versioned,
                    staging=staging,
                    source=file_copy.source,
                    destination=file_copy.destination,
                    matcher=GlobSet(
                        include=file_copy.include,
                        exclude=file_copy.effective_exclude(),
                        globstar=self.config.globstar,
                    ),
                    withheld=self.config.files.pyproject,
                    record_phase=record_phase,
                ),
            )
        entries.extend(
            _write_generated(staging=staging, file_write=file_write)
            for file_write in self.config.files.write
        )
        if self.config.files.pyproject:
            entries.append(
                _render_pyproject(
                    source_ref=source_ref,
                    staging=staging,
                    files=self.config.files,
                ),
            )
        entries_tuple = tuple(entries)
        transform_started = time.perf_counter()
        reports = apply_transforms(
            root=staging,
            transforms=self.config.transforms,
            files=entries_tuple,
            globstar=self.config.globstar,
        )
        entries_tuple = _apply_transform_destinations(entries_tuple, config=self.config)
        _record_phase(
            record_phase,
            "transforms",
            time.perf_counter() - transform_started,
        )
        leak_started = time.perf_counter()
        enforce_leak_check(root=staging, config=self.config)
        _record_phase(record_phase, "leak_check", time.perf_counter() - leak_started)
        manifest_started = time.perf_counter()
        files = tuple(
            file_entry(
                source=entry.source,
                destination=entry.destination,
                path=staging / entry.destination,
            )
            for entry in entries_tuple
        )
        _record_phase(
            record_phase,
            "final_manifest",
            time.perf_counter() - manifest_started,
        )
        return StagedTree(root=staging, files=files, transforms=reports)


@dataclass(frozen=True, slots=True, kw_only=True)
class MoveSequence:
    """Map source-root paths to exported destination paths via ordered moves.

    Applies each ``FileMove`` in order to a source-root-relative path, exactly as
    Copybara applies a sequence of ``core.move`` transforms: a whole-tree move
    (``path = ""``) relocates every path under a destination prefix, and a later
    per-subtree move relocates a matching subtree again (typically a back-move to
    the public root). ``config.reverse_file_moves`` inverts this
    exactly: the config parser rejects a non-injective sequence (two moves to
    one destination) and an identity move (``path == destination``) at load
    (``config._validate_moves_injective`` / ``config._parse_file_move``), so
    every admitted sequence is injective and the reverse is a total inverse.
    """

    moves: tuple[FileMove, ...]

    def destination_path(self, rel: str) -> str:
        """Return the exported destination path for a source-relative path.

        Args:
          rel: Rel.

        Returns:
          rel: The str.

        """
        for move in self.moves:
            rel = _relocate_path(rel, source=move.path, destination=move.destination)
        return rel


# An empty ``source`` matches the whole tree, so every path gains the ``destination``
# prefix. A non-empty ``source`` matches its exact value or any path under ``source/``,
# rewriting that prefix to ``destination``; a path matching neither is returned
# unchanged. This is the single forward relocation rule shared by the ``files.moves``
# sequence and ``move`` transforms; its inverse is
# ``config.reverse_relocation``.
def _relocate_path(path: str, *, source: str, destination: str) -> str:
    """Return ``path`` with a ``source`` prefix rewritten to ``destination``."""
    if not source:
        return f"{destination}/{path}"
    if path == source:
        return destination
    prefix = f"{source}/"
    if path.startswith(prefix):
        return f"{destination}/{path.removeprefix(prefix)}"
    return path


# A git checkout's working tree also holds what git ignores: build output, caches,
# installed gems. A clean clone, which the export CI runs from, has none of it, so a
# local export shipped files the published one never could, and failed its leak check.
def _versioned_files(
    source_ref: Path,
    *,
    commands: CommandRunner,
) -> frozenset[Path] | None:
    """Return the files git would commit under ``source_ref``; None outside git."""
    if not (
        source_ref
        / ".git"  # pragma: no mutate[case-insensitive] -- macOS cannot tell .GIT apart.
    ).exists():
        return None
    # ``--cached`` keeps a tracked file an ignore rule also matches, as a clone has it.
    listed = commands.run(
        [
            resolve_executable("git"),
            "-C",
            str(source_ref),
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ],
    )
    return frozenset(source_ref / name for name in listed.stdout.split("\0") if name)


def _copy_selected(
    source_root: Path,
    *,
    versioned: frozenset[Path] | None,
    staging: Path,
    matcher: GlobSet,
    prefixer: MoveSequence,
    source_prefix: str,
    withheld: str,
    record_phase: PhaseRecorder | None = None,
    phase_prefix: str = "",
) -> tuple[_StagedFile, ...]:
    """Copy matching ``versioned`` source files, except ``withheld``, into staging."""
    started = time.perf_counter()
    copy_sec = 0.0
    entries: list[_StagedFile] = []
    for path in sorted(source_root.rglob("*")):
        rel = path.relative_to(source_root).as_posix()
        if not matcher.matches(rel):
            continue
        if versioned is not None and path not in versioned:
            continue
        if _source_path(source_prefix=source_prefix, rel=rel) == withheld:
            continue
        if path.is_symlink():
            _validate_symlink(path=path, source_root=source_root)
        if not path.is_file() and not path.is_symlink():
            continue
        destination = prefixer.destination_path(rel)
        dest = staging / destination
        if dest.exists() or dest.is_symlink():
            source = _source_path(source_prefix=source_prefix, rel=rel)
            raise ExportError(
                f"Export destination already exists: {destination} from {source}",
            )
        dest.parent.mkdir(parents=True, exist_ok=True)
        copy_started = time.perf_counter()
        _copy_to_staging(path, dest)
        copy_sec += time.perf_counter() - copy_started
        entries.append(
            _StagedFile(
                source=_source_path(source_prefix=source_prefix, rel=rel),
                destination=destination,
            ),
        )
    total_sec = time.perf_counter() - started
    _record_phase(record_phase, f"{phase_prefix}select", max(total_sec - copy_sec, 0))
    _record_phase(record_phase, f"{phase_prefix}copy", copy_sec)
    return tuple(entries)


def _copy_additional(
    *,
    source_ref: Path,
    versioned: frozenset[Path] | None,
    staging: Path,
    source: str,
    destination: str,
    matcher: GlobSet,
    withheld: str,
    record_phase: PhaseRecorder | None = None,
) -> tuple[_StagedFile, ...]:
    """Copy one additional repo-relative source, except ``withheld``, into staging."""
    source_path = (source_ref / source).resolve()
    if not source_path.is_relative_to(source_ref):
        raise ExportError(f"Copied source escapes source checkout: {source}")
    if not source_path.exists():
        raise ExportError(f"Copied source does not exist: {source}")
    if source_path.is_file() or source_path.is_symlink():
        if versioned is not None and source_path not in versioned:
            raise ExportError(f"Copied source is ignored by git: {source}")
        if (
            matcher.matches(source_path.name)
            and PurePosixPath(source).as_posix() != withheld
        ):
            _validate_symlink(path=source_path, source_root=source_path.parent)
            return (
                _copy_file(
                    source_ref=source_ref,
                    source_path=source_path,
                    staging=staging,
                    destination=destination,
                ),
            )
        return ()
    return _copy_selected(
        source_root=source_path,
        versioned=versioned,
        staging=staging,
        matcher=matcher,
        prefixer=MoveSequence(moves=(FileMove(path="", destination=destination),)),
        source_prefix=source,
        withheld=withheld,
        record_phase=record_phase,
        phase_prefix=f"copy:{destination}.",
    )


def _source_path(*, source_prefix: str, rel: str) -> str:
    """Return the source path recorded in manifests, in one spelling per file."""
    if not source_prefix:
        return rel
    return PurePosixPath(source_prefix, rel).as_posix()


def _copy_file(
    *,
    source_ref: Path,
    source_path: Path,
    staging: Path,
    destination: str,
) -> _StagedFile:
    """Copy one source file into staging and return its file mapping."""
    dest = staging / destination
    if dest.exists() or dest.is_symlink():
        source = source_path.relative_to(source_ref).as_posix()
        raise ExportError(
            f"Export destination already exists: {destination} from {source}",
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    _copy_to_staging(source_path, dest)
    return _StagedFile(
        source=source_path.relative_to(source_ref).as_posix(),
        destination=destination,
    )


def _write_generated(staging: Path, file_write: FileWrite) -> _StagedFile:
    """Write one generated file into staging and return its file mapping."""
    dest = staging / file_write.path
    if dest.exists() or dest.is_symlink():
        raise ExportError(f"Export destination already exists: {file_write.path}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(file_write.content, encoding="utf-8")
    return _StagedFile(
        source=f"<generated:{file_write.path}>",
        destination=file_write.path,
    )


def _render_pyproject(
    *,
    source_ref: Path,
    staging: Path,
    files: FileSelection,
) -> _StagedFile:
    """Render the export's root ``pyproject.toml`` from the project file and base."""
    dest = staging / "pyproject.toml"
    if dest.exists() or dest.is_symlink():
        raise ExportError(
            f"Export destination already exists: pyproject.toml from {files.pyproject}",
        )
    try:
        text = PyprojectSource.load(files, source_ref=source_ref).render()
    except (OSError, DeltaError) as err:
        raise ExportError(
            f"Cannot render pyproject.toml from {files.pyproject}: {err}",
        ) from err
    dest.write_bytes(text.encode())
    return _StagedFile(source=files.pyproject, destination="pyproject.toml")


def _copy_to_staging(source: Path, destination: Path) -> None:
    """Copy source metadata while keeping the private staging file mutable."""
    shutil.copy2(source, destination, follow_symlinks=False)
    if not destination.is_symlink():
        destination.chmod(destination.stat().st_mode | stat.S_IWUSR)


def _validate_symlink(path: Path, source_root: Path) -> None:
    """Reject symlinks that escape the selected source root."""
    target = path.resolve()
    if not target.is_relative_to(source_root):
        raise ExportError(f"Symlink points outside source root: {path}")


def _record_phase(
    record_phase: PhaseRecorder | None,
    phase: str,
    elapsed_sec: float,
) -> None:
    """Record an optional benchmark phase without coupling staging to scripts."""
    if record_phase is not None:
        record_phase(phase, elapsed_sec)


def _apply_transform_destinations(
    entries: tuple[_StagedFile, ...],
    *,
    config: WorkflowConfig,
) -> tuple[_StagedFile, ...]:
    """Update manifest destinations for transforms that relocate staged files."""
    for transform in config.transforms:
        if transform.type != "move":
            continue
        entries = tuple(
            _StagedFile(
                source=entry.source,
                destination=_relocate_path(
                    entry.destination,
                    source=transform.path,
                    destination=transform.destination,
                ),
            )
            for entry in entries
        )
    return entries
