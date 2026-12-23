"""Render a package's public ``pyproject.toml`` from two plain ones.

The *base*, usually the source repository's root ``pyproject.toml``, holds what every
package shares. The *project file*, the package's own ``pyproject.toml`` in the source
checkout, holds what describes that package. Both are ordinary TOML that the source
repository's own tools read. The public file is the base with the project file merged
over it, key by key: where both state a key, the project file's value stands.

What only one side should see is marked, in either file:

- Lines from ``# copybarista:internal:start`` to ``# copybarista:internal:end``, and
  each line ending in ``# copybarista:internal``, never ship.
- Lines from ``# copybarista:external:start`` to ``# copybarista:external:end``, and
  each line ending in ``# copybarista:external``, are comments in the source checkout
  and ship uncommented. A project file states its public checker settings this way: a
  live ``[tool.ruff]`` there would hide the root's from ruff.

The config may also name text to replace in the base, such as a placeholder for the
package's name.

A comment above a key or table goes with it. A key the project file replaces takes that
file's comment, or keeps the base's when it gives none.

Export renders the file (``PyprojectSource.render``); import writes a public edit back
into the project file (``PyprojectSource.fold``). A public edit to anything else, a
shared setting or an external one, is refused: it would change every package, or lines
that are comments here. When the source changed since the export the edit started from,
the edit is replayed key by key onto the current render (``PyprojectSource.merge``);
only a value both sides changed conflicts.

Comments are maintained in the source repository alone. A public edit may change,
add, and delete keys, tables, and list entries: a deleted one takes the comment
lines it owns, a changed value keeps the comment beside it, and a new table comes
with the blank line that sets it apart. Any other comment, blank-line, or indent
edit is rejected, so its author proposes it in the source repository. A fold is
checked by rendering it: one that does not reproduce the public file is rejected
rather than stored.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, cast

import itertools
import tomllib

from copybarista import delta_render
from copybarista.config import Transform, load_config
from copybarista.delta_derive import derive_values
from copybarista.delta_render import DeltaError, render, split_op
from copybarista.errors import TransformError
from copybarista.toml_layout import LayoutError, layout
from copybarista.toml_lines import Document, KeyPath, LinesError, parse, value_key
from copybarista.transforms import strip_source_text, uncomment_source_text


if TYPE_CHECKING:
    from pathlib import Path

    from copybarista.config import FileSelection


@dataclass(frozen=True, slots=True, kw_only=True)
class PyprojectSource:
    """The two files a package's public ``pyproject.toml`` is merged from.

    Attributes:
      shared: The base as it ships: private lines dropped, public ones uncommented,
        and the config's replacements made.
      project: The package's own ``pyproject.toml``, as stored.

    """

    shared: str
    project: str

    @classmethod
    def load(cls, files: FileSelection, *, source_ref: Path) -> PyprojectSource:
        """Read the base and the project file ``files`` names.

        Args:
          files: The config's ``[files]``, with a ``pyproject``.
          source_ref: Source checkout root both paths are relative to.

        Returns:
          source: The two files, the base as it ships.

        Raises:
          DeltaError: A file is not UTF-8 TOML, or leaves a marked block unclosed.

        """
        shared = _public(
            _read(source_ref / files.pyproject_base),
            source=files.pyproject_base,
        )
        for old, new in files.pyproject_replace:
            shared = shared.replace(old, new)
        _parsed(shared, source=f"{files.pyproject_base} after its replacements")
        project = _read(source_ref / files.pyproject)
        # Read here, not at the render, so an unclosed block names its file.
        _public(project, source=files.pyproject)
        return cls(shared=shared, project=project)

    def render(self) -> str:
        """Return the package's public ``pyproject.toml`` text."""
        own = _public(self.project, source="the project file")
        return _one_newline(render(self.shared, own))

    def fold(self, public: str) -> PyprojectSource:
        """Return this source with ``public``'s edits written into the project file.

        Args:
          public: An edited ``pyproject.toml``, such as a public contribution.

        Returns:
          source: This source with its new ``project``.

        Raises:
          DeltaError: ``public`` is not TOML, edits a comment, blank line, or indent
            that no value edit explains, or edits what the project file does not hold.

        """
        shipped = self.render()
        edit = _value_edit(shipped, public)
        # What an external block states is a comment here, so no edit can reach it.
        own = _paths(_shipped_live(self.project, source="the project file"))
        known = _paths(shipped)
        for path in _edited(edit):
            if not _is_owned(path, own=own, known=known):
                raise DeltaError(
                    f"The public pyproject.toml edits {'.'.join(path)!r}, which the "
                    "package's own pyproject.toml does not hold; it is maintained in "
                    "the source repository, so propose that change there",
                )
        folded = replace(self, project=render(self.project, edit))
        rendered = folded.render()
        if not same_render(rendered, public):
            raise DeltaError(
                "The folded project file does not reproduce the public "
                "pyproject.toml; first difference at "
                f"{_first_difference(rendered, public)}",
            )
        return folded

    # The contributor edited the public base, not this render: the source may have
    # changed since that export. Their edit is replayed key by key onto this render,
    # so source drift beside it, a comment or a key, survives without a conflict.
    def merge(self, *, base: str, head: str) -> PyprojectSource:
        """Return this source with the public edit of ``base`` into ``head`` folded in.

        Args:
          base: The exported ``pyproject.toml`` the contributor started from.
          head: Their edit of it.

        Returns:
          source: This source with its new ``project``.

        Raises:
          DeltaConflictError: The source changed a value the edit also changes, or
            deleted one it edits.
          DeltaError: ``head`` is not TOML, or edits what ``fold`` refuses.

        """
        edit = _value_edit(base, head)
        current = self.render()
        if (path := _overlap(base=base, current=current, head=head)) is not None:
            raise DeltaConflictError(
                f"The source changed {'.'.join(path)!r} since the public base, "
                "and the public edit changes it too",
            )
        # The source already made every change the edit makes.
        if _content(current) == _content(head):
            return self
        try:
            merged = _one_newline(render(current, edit))
        except DeltaError as err:
            raise DeltaConflictError(
                f"The public edit no longer applies to the source: {err}",
            ) from err
        return self.fold(merged)


class DeltaConflictError(DeltaError):
    """The source and a public edit changed the same value since the public base."""


def same_render(left: str, right: str) -> bool:
    """Return whether ``left`` and ``right`` differ only in spelling.

    Args:
      left: A ``pyproject.toml`` text.
      right: Another.

    Returns:
      same: Whether content, every comment in place, and the blank lines and
        indentation between lines agree; only spacing within a line, quoting,
        and line breaks inside a value may differ.

    Raises:
      DeltaError: Either text is not TOML.

    """
    try:
        return _content(left) == _content(right) and layout(left) == layout(right)
    except (tomllib.TOMLDecodeError, LayoutError) as err:
        raise DeltaError(f"Cannot parse a pyproject.toml: {err}") from err


def rendered_pyproject(config_path: Path, *, source_ref: Path) -> str:
    """Return the ``pyproject.toml`` a package's export ships.

    Args:
      config_path: The package's ``copy.barista.toml``.
      source_ref: Source checkout root.

    Returns:
      text: The rendered file, or ``""`` when the config renders none.

    """
    files = load_config(config_path).files
    if not files.pyproject:
        return ""
    return PyprojectSource.load(files, source_ref=source_ref).render()


def pyproject_inputs(config_path: Path) -> tuple[str, ...]:
    """Return the checkout-relative files a package's ``pyproject.toml`` renders from.

    Args:
      config_path: The package's ``copy.barista.toml``.

    Returns:
      paths: The project file and its base; empty when the config renders none.

    """
    files = load_config(config_path).files
    return (files.pyproject, files.pyproject_base) if files.pyproject else ()


def _read(path: Path) -> str:
    """Read UTF-8 ``path``, reporting a decode error as a ``DeltaError``."""
    try:
        return path.read_bytes().decode()
    except UnicodeDecodeError as err:
        raise DeltaError(f"Cannot parse {path}: {err}") from err


def _public(text: str, *, source: str) -> str:
    """Return ``text`` as it ships: private lines dropped, public ones uncommented."""
    text = _shipped_live(text, source=source)
    public = "# copybarista:external"
    try:
        for start, end in ((f"{public}:start", f"{public}:end"), (public, "")):
            text, _ = uncomment_source_text(
                text,
                Transform(
                    id=source,
                    type="uncomment",
                    path=source,
                    start=start,
                    end=end,
                ),
            )
    except TransformError as err:
        raise DeltaError(f"Cannot parse {source}: {err}") from err
    _parsed(text, source=source)
    return text


def _shipped_live(text: str, *, source: str) -> str:
    """Return ``text`` without its private lines, the public ones still comments."""
    private = "# copybarista:internal"
    block = Transform(
        id=source,
        type="strip_block",
        path=source,
        start=f"{private}:start",
        end=f"{private}:end",
    )
    line = Transform(id=source, type="internal_lines", path=source, start=private)
    try:
        return strip_source_text(strip_source_text(text, block), line)
    except TransformError as err:
        raise DeltaError(f"Cannot parse {source}: {err}") from err


def _paths(text: str) -> frozenset[KeyPath]:
    """Return the path of every table and key ``text`` states, and of each parent."""
    stated = [
        (*block.path, *key)
        for block in parse(text).blocks
        for key in ((), *(entry.key for entry in block.entries))
    ]
    return frozenset(path[:n] for path in stated for n in range(len(path) + 1))


def _edited(edit: str) -> list[KeyPath]:
    """Return the path of each key and table the operations of ``edit`` name."""
    paths: list[KeyPath] = []
    for block in parse(edit).blocks:
        at = (*block.path[:-1], split_op(block.path)[1][-1]) if block.path else ()
        if block.header and (block.array or not block.entries):
            paths.append(at)
            continue
        for entry in block.entries:
            op, key = split_op(entry.key)
            # An anchored key is named after the part holding its anchor.
            paths.append((*at, *(split_op(key[1:])[1] if op == "^" else key)))
    return paths


# A key the project file states is edited there. A new one goes there too, unless the
# deepest table it joins is one the project file lacks: that is the base's, and stating
# part of ``[tool.ruff]`` in the project file would hide the rest from ruff.
def _is_owned(
    path: KeyPath,
    *,
    own: frozenset[KeyPath],
    known: frozenset[KeyPath],
) -> bool:
    """Return whether an edit of ``path`` belongs in the project file."""
    joined = (path[:n] for n in range(len(path), -1, -1))
    # Every tool shares ``[tool]``, so a new tool's table joins no one's.
    return next(at for at in joined if at in known and at != ("tool",)) in own


# Comments come from the monorepo alone. A value edit moves only the lines it owns, so
# any other comment, blank-line, or indent change is sent back there: folded, the next
# export would carry it; dropped, it would silently revert.
def _value_edit(shipped: str, public: str) -> str:
    """Return the value operations turning ``shipped`` into ``public``, comments aside."""
    _parsed(public, source="the public pyproject.toml")
    edit = derive_values(shipped, public)
    explained = _one_newline(delta_render.render(shipped, edit))
    if layout(explained) != layout(public):
        raise DeltaError(
            "The public pyproject.toml edits a comment, blank line, or indent "
            "that no value edit explains; comments are maintained in the source "
            "repository, so propose that change there. First difference at "
            f"{_first_difference(explained, public)}",
        )
    return edit


def _overlap(*, base: str, current: str, head: str) -> tuple[str, ...] | None:
    """Return the first value both ``current`` and ``head`` changed from ``base``."""
    old, ours, theirs = (_leaves(_content(text)) for text in (base, current, head))
    missing = object()
    return next(
        (
            path
            for path in sorted({*old, *ours, *theirs})
            if theirs.get(path, missing) != old.get(path, missing)
            and ours.get(path, missing)
            not in (old.get(path, missing), theirs.get(path, missing))
        ),
        None,
    )


def _leaves(value: object, at: tuple[str, ...] = ()) -> dict[tuple[str, ...], object]:
    """Return every non-table value under ``value`` by its key path."""
    if not isinstance(value, dict):
        return {at: value}
    return {
        path: leaf
        for key, nested in cast(dict[str, object], value).items()
        for path, leaf in _leaves(nested, (*at, key)).items()
    }


def _one_newline(text: str) -> str:
    """End ``text`` with exactly one newline, as the end-of-file fixer requires."""
    return text.rstrip("\n") + "\n"


def _content(text: str) -> object:
    """Return what ``text``'s TOML content compares by."""
    return value_key(tomllib.loads(text))


# Spacing within a line never fails the check, so it names a line only when nothing
# else does: spaces inside a string, or a blank line closing one file. The indent
# opening a line always does. The two texts differ, so some line does, if only in its
# line break.
def _first_difference(rendered: str, public: str) -> str:
    """Return ``line N: public '...', render '...'`` for the first line that differs."""
    pairs = list(
        enumerate(
            itertools.zip_longest(
                public.splitlines(keepends=True),
                rendered.splitlines(keepends=True),
            ),
            start=1,
        ),
    )
    number, (want, got) = next(
        itertools.chain(
            (
                (n, pair)
                for n, pair in pairs
                if _spelled(pair[0] or "") != _spelled(pair[1] or "")
            ),
            ((n, pair) for n, pair in pairs if pair[0] != pair[1]),
        ),
    )
    return f"line {number}: public {_shown(want)}, render {_shown(got)}"


def _shown(line: str | None) -> str:
    """Return ``line`` quoted without its line break, or ``end of file`` past the end."""
    return "end of file" if line is None else repr(line.rstrip("\r\n"))


def _spelled(line: str) -> str:
    """Return ``line``'s indent, then the rest with its spaces removed."""
    body = line.lstrip(" \t")
    return line[: len(line) - len(body)] + "".join(body.split())


def _parsed(text: str, *, source: str) -> Document:
    """Split ``text`` into lines, reporting a syntax error in ``source``."""
    try:
        return parse(text)
    except LinesError as err:
        raise DeltaError(f"Cannot parse {source}: {err}") from err
