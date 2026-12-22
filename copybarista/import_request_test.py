"""Tests for change-request imports from public trees."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from subprocess import CompletedProcess
from typing import TYPE_CHECKING, Literal, cast

import dataclasses
import functools
import json
import shutil
import stat
import subprocess
import tempfile
import tomllib

import pytest

from copybarista import import_request, transforms
from copybarista.cli import main
from copybarista.commands import CommandResult
from copybarista.config import (
    FileCopy,
    FileMove,
    Transform,
    WorkflowConfig,
    load_config,
    parse_config,
    reverse_file_moves,
    reverse_relocation,
)
from copybarista.errors import ConfigError, ImportRequestError
from copybarista.export import export_folder
from copybarista.import_request import (
    ChangeAction,
    ChangeRequestImporter,
    ImportChange,
    ImportPlan,
    ImportRequest,
    ImportResult,
    PathMapper,
    TreeEntry,
    TreeSnapshot,
    _anchor_source_only_regions,
    _capture_originals,
    _carries_pyproject_change,
    _contains_public_change,
    _format_matches,
    _not_reversed,
    _recomment_block,
    _removed_regions,
    _reverse_else_blocks,
    _reverse_replace,
    _splice_public_edits,
    _splice_source_only_regions,
    _three_way_merge,
    import_change_request,
)
from copybarista.lib.userdirs import cache_dir
from copybarista.pyproject import PyprojectSource
from copybarista.transforms import strip_source_text, uncomment_source_text
from copybarista.transforms_test import biome_lock_is_free
from copybarista.workflow import MoveSequence, _relocate_path


if TYPE_CHECKING:
    from collections.abc import Callable

    from copybarista.globs import Globstar


def test_import_public_edit_maps_to_source_root_and_reverses_replace(tmp_path: Path):
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
        ),
    )

    assert [
        (change.public, change.source, change.action) for change in result.changes
    ] == [("pkg/module.py", "internal/demo/pkg/module.py", "modified")]
    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == ("from internal.demo import api\nVALUE = 'head'\n")


def test_tree_snapshot_ignores_vcs_metadata(tmp_path: Path):
    root = tmp_path / "checkout"
    (root / ".git" / "objects").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / ".hg").mkdir()
    (root / ".hg" / "requires").write_text("revlogv1\n", encoding="utf-8")
    (root / "README.md").write_text("public\n", encoding="utf-8")

    assert sorted(TreeSnapshot.from_root(root).entries) == ["README.md"]


def test_import_no_verify_ignores_vcs_metadata_changes(tmp_path: Path):
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / ".git").mkdir()
    (public_head / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            verify=False,
        ),
    )

    assert result.changes == ()
    assert not (destination / ".git").exists()


def test_import_root_source_root_keeps_paths_relative(tmp_path: Path):
    paths = _fixture(tmp_path, source_root="")
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'root'\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
        ),
    )

    assert result.changes[0].source == "pkg/module.py"
    assert (destination / "pkg/module.py").read_text(encoding="utf-8") == (
        "from internal.demo import api\nVALUE = 'root'\n"
    )


def test_import_strips_destination_prefix_before_mapping(tmp_path: Path):
    paths = _fixture(tmp_path, destination_prefix="demo")
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "demo" / "pkg" / "module.py").write_text(
        "from copybarista.public import api\nVALUE = 'prefixed'\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
        ),
    )

    assert result.changes[0].public == "demo/pkg/module.py"
    assert result.changes[0].source == "internal/demo/pkg/module.py"
    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == "from internal.demo import api\nVALUE = 'prefixed'\n"


def test_import_maps_extra_copy_destination_to_source(tmp_path: Path):
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[files.moves]]
        path = ""
        destination = "demo"

        [[files.copy]]
        source = "shared/web"
        destination = "demo/lib/web"
        include = ["*.py"]
        exclude = ["*_test.py"]
        """,
        encoding="utf-8",
    )

    mapper = PathMapper(config=load_config(config))

    assert mapper.source_path("demo/lib/web/search.py") == "shared/web/search.py"
    with pytest.raises(ImportRequestError, match="unmapped"):
        mapper.source_path("demo/lib/web/search_test.py")


def test_import_maps_extra_copy_file_destination_to_source(tmp_path: Path):
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[files.copy]]
        source = "shared/json.py"
        destination = "demo/lib/json.py"
        """,
        encoding="utf-8",
    )

    mapper = PathMapper(config=load_config(config))

    assert mapper.source_path("demo/lib/json.py") == "shared/json.py"


def test_import_maps_root_copy_destination_to_source(tmp_path: Path):
    """A `[[files.copy]]` with `destination = "."` maps its whole tree back.

    Verbatim-ship staging dirs (e.g. `<pkg>/.export`) copy to the public root
    (`destination = "."`), so public edits to both root files and nested
    metadata must map back to `<source>/<path>` instead of falling through to
    identity paths outside the package source.
    """
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[files.moves]]
        path = ""
        destination = "demo"

        [[files.copy]]
        source = "internal/demo/.export"
        destination = "."
        """,
        encoding="utf-8",
    )

    mapper = PathMapper(config=load_config(config))

    assert (
        mapper.source_path("pyproject.toml") == "internal/demo/.export/pyproject.toml"
    )
    assert (
        mapper.source_path("CONTRIBUTING.md") == "internal/demo/.export/CONTRIBUTING.md"
    )
    assert mapper.source_path("LICENSES/README.md") == (
        "internal/demo/.export/LICENSES/README.md"
    )
    assert mapper.source_path(".github/workflows/ci.yml") == (
        "internal/demo/.export/.github/workflows/ci.yml"
    )


def test_import_root_copy_yields_to_narrower_copy(tmp_path: Path):
    """A dedicated subtree copy owns its destination ahead of a root copy."""
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[files.moves]]
        path = ""
        destination = "demo"

        [[files.copy]]
        source = "internal/demo/.export"
        destination = "."

        [[files.copy]]
        source = "shared/licenses"
        destination = "LICENSES"

        [[files.copy]]
        source = "shared/workflows"
        destination = ".github/workflows"
        """,
        encoding="utf-8",
    )

    mapper = PathMapper(config=load_config(config))

    assert mapper.source_path("LICENSES/README.md") == "shared/licenses/README.md"
    assert mapper.source_path(".github/workflows/ci.yml") == ("shared/workflows/ci.yml")


def test_import_root_copy_yields_to_back_move(tmp_path: Path):
    """A root path a `[[files.moves]]` back-move keeps maps to the main sweep.

    When a package nests under a whole-tree move but a repo-metadata file
    (e.g. `README.md`) is moved back to the public root by an ordered back-move,
    that file is placed by the main source-root selection (a back-move in
    Copybara), NOT by the verbatim-ship `.export` copy to `.`. The reverse map
    must therefore return `<source_root>/README.md`, not `<source>/.export/...`.

    Regression: the `destination = "."` copy claimed EVERY root-level path
    matching its `**` include, so `README.md` wrongly mapped into `.export/`.
    On re-export the imported tree then held README.md at both the root (via
    the main sweep) and inside `.export` (via the copy), colliding with
    ``Export destination already exists: ./README.md``. Matches real Copybara
    reverse, which maps a public-root `README.md` back to `<source_root>`.
    """
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[files.moves]]
        path = ""
        destination = "demo"

        [[files.moves]]
        path = "demo/README.md"
        destination = "README.md"

        [[files.moves]]
        path = "demo/docs"
        destination = "docs"

        [[files.copy]]
        source = "internal/demo/.export"
        destination = "."
        """,
        encoding="utf-8",
    )

    mapper = PathMapper(config=load_config(config))

    # README stays at root via the back-move -> main sweep source.
    assert mapper.source_path("README.md") == "internal/demo/README.md"
    # A non-excluded root file is still owned by the .export copy.
    assert (
        mapper.source_path("pyproject.toml") == "internal/demo/.export/pyproject.toml"
    )
    # Nested back-moves also stay with the main source-root sweep.
    assert mapper.source_path("docs/guide.md") == "internal/demo/docs/guide.md"


_BASE = b"a\nb\nc\nd\ne\n"
_HEAD = b"a\nB\nc\nd\ne\n"


def _file(data: bytes, *, executable: bool = False) -> TreeEntry:
    """Return a regular-file entry holding ``data``."""
    return TreeEntry(kind="file", data=data, executable=executable)


@pytest.mark.parametrize(
    ("base", "ours", "head", "contained"),
    [
        pytest.param(None, _file(_HEAD), _file(_HEAD), True, id="public-adds-kept"),
        pytest.param(None, None, _file(_HEAD), False, id="public-adds-dropped"),
        pytest.param(None, _file(_BASE), _file(_HEAD), False, id="public-adds-differs"),
        pytest.param(_file(_BASE), None, None, True, id="public-deletes-kept"),
        pytest.param(
            _file(_BASE),
            _file(_BASE),
            None,
            False,
            id="public-deletes-undone",
        ),
        pytest.param(_file(_BASE), None, _file(_HEAD), False, id="loop-deleted-it"),
        pytest.param(
            _file(_BASE),
            _file(b"a\nB\nc\nD\ne\n"),
            _file(_HEAD),
            True,
            id="loop-edit-one-line-away",
        ),
        pytest.param(
            _file(_BASE),
            _file(b"a\nb\nc\nD\ne\n"),
            _file(_HEAD),
            False,
            id="public-hunk-dropped",
        ),
        pytest.param(
            _file(_BASE),
            _file(b"a\nX\nc\nd\ne\n"),
            _file(_HEAD),
            False,
            id="conflict",
        ),
        pytest.param(
            _file(_BASE),
            _file(_HEAD),
            _file(_HEAD, executable=True),
            False,
            id="mode-change-dropped",
        ),
        pytest.param(
            _file(_BASE, executable=True),
            _file(_HEAD, executable=True),
            _file(_HEAD, executable=True),
            True,
            id="mode-kept",
        ),
        pytest.param(
            _file(_BASE),
            _file(b"a\nB\nc\nD\ne\n", executable=True),
            _file(_HEAD, executable=True),
            True,
            id="mode-change-kept-beside-drift",
        ),
        pytest.param(
            _file(_BASE),
            _file(b"a\nB\nc\nD\ne\n", executable=True),
            _file(_HEAD),
            True,
            id="loop-mode-drift",
        ),
        pytest.param(
            _file(_BASE),
            TreeEntry(kind="symlink", data=b"elsewhere"),
            TreeEntry(kind="symlink", data=b"target"),
            False,
            id="symlink-differs",
        ),
        pytest.param(
            _file(b"x\n"),
            TreeEntry(kind="symlink", data=b"y\n"),
            _file(b"y\n"),
            False,
            id="loop-link-for-public-file",
        ),
        pytest.param(
            _file(b"x\n"),
            _file(b"y\n"),
            TreeEntry(kind="symlink", data=b"y\n"),
            False,
            id="loop-file-for-public-link",
        ),
        pytest.param(
            TreeEntry(kind="symlink", data=b"x\n"),
            _file(b"y\n", executable=True),
            _file(b"y\n"),
            False,
            id="public-type-change-differs",
        ),
        pytest.param(
            _file(b"\x00binary\n"),
            _file(b"\x00ours\n"),
            _file(b"\x00head\n"),
            False,
            id="binary-differs",
        ),
    ],
)
def test_a_public_change_is_contained_only_where_the_render_carries_it(
    base: TreeEntry | None,
    ours: TreeEntry | None,
    head: TreeEntry | None,
    *,
    contained: bool,
) -> None:
    assert _contains_public_change(base=base, ours=ours, head=head) is contained


@pytest.mark.parametrize(
    ("base", "ours", "head", "carried"),
    [
        pytest.param(
            b"b = 1\n",
            b"n = 0\nb = 3\n",
            b"b = 3\n",
            True,
            id="value-set-beside-drift",
        ),
        pytest.param(b"b = 1\n", b"b = 1\n", b"b = 3\n", False, id="value-dropped"),
        pytest.param(
            b"b = 1\n",
            b"b = 1\n",
            b"b = 1\nn = 2\n",
            False,
            id="key-add-dropped",
        ),
        pytest.param(
            b"[t]\nb = 1\nc = 1\n",
            b"[t]\nb = 1\n",
            b"[t]\nb = 1\n",
            True,
            id="nested-removal-kept",
        ),
        pytest.param(
            b"[t]\nb = 1\nc = 1\n",
            b"[t]\nb = 1\nc = 1\n",
            b"[t]\nb = 1\n",
            False,
            id="nested-removal-undone",
        ),
        pytest.param(None, None, b"b = 3\n", False, id="public-adds-dropped"),
        pytest.param(None, b"b = 3\n", b"b = 3\n", True, id="public-adds-kept"),
        pytest.param(b"b = 1\n", None, None, True, id="public-deletes-kept"),
    ],
)
def test_a_pyproject_change_is_carried_by_key(
    base: bytes | None,
    ours: bytes | None,
    head: bytes | None,
    *,
    carried: bool,
) -> None:
    """The delta folds by key, so loop's own keys and comments beside it are fine."""

    def entry(data: bytes | None) -> TreeEntry | None:
        return None if data is None else _file(data)

    assert (
        _carries_pyproject_change(base=entry(base), ours=entry(ours), head=entry(head))
        is carried
    )


class _Ruff:
    """Ruff as a process that rewrites the spans it was scripted for.

    ``format`` rewrites each scripted span in every ``.py`` file under its path,
    and, as Ruff does, leaves a file it would not change unwritten; ``check --fix``
    changes nothing. What the merge decides is the subject, not what Ruff prints,
    which ``transforms_test`` checks against the real one.
    """

    formatted: dict[str, str] = {}  # noqa: RUF012 -- each test sets its own.

    def run(self, argv: list[str], *, cwd: Path | None = None, **_: object) -> None:
        assert cwd is not None
        if "format" not in argv:
            return
        target = cwd / argv[-1]
        for path in [target] if target.is_file() else sorted(target.rglob("*.py")):
            original = text = path.read_text(encoding="utf-8")
            for span, formatted in self.formatted.items():
                text = text.replace(span, formatted)
            if text != original:
                path.write_text(text, encoding="utf-8")


def test_merge_import_accepts_a_public_change_the_export_reformats(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Formatting alone, ruff's on the render and none on public, is not a loss."""
    monkeypatch.setattr(_Ruff, "formatted", {"max(\n    1,\n    2\n)": "max(1, 2)"})
    monkeypatch.setattr(import_request, "CommandRunner", _Ruff)
    monkeypatch.setattr(transforms, "CommandRunner", _Ruff)
    source_base = tmp_path / "source-base"
    (source_base / "pkg").mkdir(parents=True)
    (source_base / "pkg/module.py").write_text("VALUE = 1\n", encoding="utf-8")
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = ""

        [files]
        include = ["**"]

        [[transform]]
        type = "ruff_format"
        path = "."
        """,
        encoding="utf-8",
    )
    config = load_config(config_path)
    public_base = tmp_path / "public-base"
    export_folder(
        config=config,
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    public_head = _copy_tree(public_base, destination=tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "VALUE = 1\nCALL = max(\n    1,\n    2\n)\n",
        encoding="utf-8",
    )
    # Source drift away from the edit, so the change merges rather than applies.
    (source_base / "pkg/module.py").write_text(
        "LOCAL = 0\nVALUE = 1\n",
        encoding="utf-8",
    )
    destination = _copy_tree(source_base, destination=tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=config,
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [change.outcome for change in result.changes] == ["merged"]
    assert (destination / "pkg/module.py").read_text(encoding="utf-8") == (
        "LOCAL = 0\nVALUE = 1\nCALL = max(1, 2)\n"
    )


def _flat_config(tmp_path: Path) -> WorkflowConfig:
    """Return a config that ships the source tree as is."""
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = ""

        [files]
        include = ["**"]
        """,
        encoding="utf-8",
    )
    return load_config(config_path)


def _merge_import(
    tmp_path: Path,
    *,
    source_base: Path,
    public_base: Path,
    public_head: Path,
) -> tuple[ImportResult, Path]:
    """Merge-import ``public_base`` to ``public_head``; return the result and tree."""
    destination = _copy_tree(source_base, destination=tmp_path / "destination")
    result = import_change_request(
        ImportRequest(
            config=_flat_config(tmp_path),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )
    return result, destination


def test_merge_import_raises_on_a_public_change_its_plan_dropped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """The check reads public's own diff, so a change the plan never held still counts."""
    source_base = tmp_path / "source-base"
    source_base.mkdir()
    for name in ("kept.py", "dropped.py"):
        (source_base / name).write_text("V = 1\n", encoding="utf-8")
    public_base = _copy_tree(source_base, destination=tmp_path / "public-base")
    public_head = _copy_tree(source_base, destination=tmp_path / "public-head")
    for name in ("kept.py", "dropped.py"):
        (public_head / name).write_text("V = 2\n", encoding="utf-8")
    planned = ChangeRequestImporter.plan

    def drop(self: ChangeRequestImporter) -> ImportPlan:
        plan = planned(self)
        return ImportPlan(
            changes=tuple(c for c in plan.changes if c.public != "dropped.py"),
        )

    monkeypatch.setattr(ChangeRequestImporter, "plan", drop)

    with pytest.raises(
        ImportRequestError,
        match=r"^Imported source tree does not reproduce the public change to: dropped\.py$",
    ):
        _ = _merge_import(
            tmp_path,
            source_base=source_base,
            public_base=public_base,
            public_head=public_head,
        )


def test_merge_import_writes_a_file_the_source_no_longer_holds(tmp_path: Path):
    """Its directories are made too, however many the source dropped."""
    source_base = tmp_path / "source-base"
    (source_base / "top.py").parent.mkdir(parents=True)
    (source_base / "top.py").write_text("TOP = 1\n", encoding="utf-8")
    public_base = _copy_tree(source_base, destination=tmp_path / "public-base")
    (public_base / "a/b").mkdir(parents=True)
    (public_base / "a/b/new.py").write_text("", encoding="utf-8")
    public_head = _copy_tree(public_base, destination=tmp_path / "public-head")
    (public_head / "a/b/new.py").write_text("NEW = 1\n", encoding="utf-8")

    result, destination = _merge_import(
        tmp_path,
        source_base=source_base,
        public_base=public_base,
        public_head=public_head,
    )

    assert [change.outcome for change in result.changes] == ["merged"]
    assert (destination / "a/b/new.py").read_text(encoding="utf-8") == "NEW = 1\n"


def test_merge_import_makes_every_directory_a_dropped_source_lacks(tmp_path: Path):
    """Public's new files and a file it turned into a directory land under any depth."""
    source_base = tmp_path / "source-base"
    source_base.mkdir()
    (source_base / "top.py").write_text("TOP = 1\n", encoding="utf-8")
    public_base = _copy_tree(source_base, destination=tmp_path / "public-base")
    (public_base / "a").mkdir()
    (public_base / "a/b").write_text("B = 1\n", encoding="utf-8")
    public_head = _copy_tree(source_base, destination=tmp_path / "public-head")
    (public_head / "a/b").mkdir(parents=True)
    (public_head / "a/b/c.py").write_text("C = 1\n", encoding="utf-8")
    (public_head / "x/y").mkdir(parents=True)
    (public_head / "x/y/z.py").write_text("Z = 1\n", encoding="utf-8")

    _, destination = _merge_import(
        tmp_path,
        source_base=source_base,
        public_base=public_base,
        public_head=public_head,
    )

    assert (destination / "a/b/c.py").read_text(encoding="utf-8") == "C = 1\n"
    assert (destination / "x/y/z.py").read_text(encoding="utf-8") == "Z = 1\n"


def test_merge_import_conflicts_on_a_file_both_sides_added(tmp_path: Path):
    source_base = tmp_path / "source-base"
    source_base.mkdir()
    (source_base / "new.py").write_text("LOCAL = 1\n", encoding="utf-8")
    public_base = tmp_path / "public-base"
    public_base.mkdir()
    public_head = tmp_path / "public-head"
    public_head.mkdir()
    (public_head / "new.py").write_text("PUBLIC = 1\n", encoding="utf-8")

    with pytest.raises(ImportRequestError, match=r"conflicts in: new\.py"):
        _ = _merge_import(
            tmp_path,
            source_base=source_base,
            public_base=public_base,
            public_head=public_head,
        )


def test_merge_import_replaces_a_drifted_file_public_turned_from_a_link(tmp_path: Path):
    """A type change force-propagates; it is never merged against the link's text."""
    source_base = tmp_path / "source-base"
    source_base.mkdir()
    (source_base / "link").write_text("local\n", encoding="utf-8")
    public_base = tmp_path / "public-base"
    public_base.mkdir()
    (public_base / "link").symlink_to("target.txt")
    public_head = tmp_path / "public-head"
    public_head.mkdir()
    (public_head / "link").write_text("public\n", encoding="utf-8")

    result, destination = _merge_import(
        tmp_path,
        source_base=source_base,
        public_base=public_base,
        public_head=public_head,
    )

    assert [change.action for change in result.changes] == ["type_changed"]
    assert (destination / "link").read_text(encoding="utf-8") == "public\n"


def test_merge_import_retargets_a_link_whose_new_target_is_missing(tmp_path: Path):
    """A link head is propagated as a link, never read through."""
    source_base = tmp_path / "source-base"
    source_base.mkdir()
    (source_base / "link").symlink_to("a")
    public_base = _copy_tree(source_base, destination=tmp_path / "public-base")
    public_head = tmp_path / "public-head"
    public_head.mkdir()
    (public_head / "link").symlink_to("nowhere")

    _, destination = _merge_import(
        tmp_path,
        source_base=source_base,
        public_base=public_base,
        public_head=public_head,
    )

    assert (destination / "link").readlink() == Path("nowhere")


def test_merge_import_raises_when_its_writes_do_not_reexport_the_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A change written to the wrong source path is caught, not recorded."""
    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/__init__.py").write_text(
        "VALUE = 'source'\n",
        encoding="utf-8",
    )
    (source_base / "shared").mkdir()
    (source_base / "shared/util.py").write_text("X = 1\n", encoding="utf-8")
    (source_base / "shared/zed.py").write_text("Z = 1\n", encoding="utf-8")
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"
        globstar = "zero_or_more"

        [files]
        include = ["**"]

        [[files.moves]]
        path = ""
        destination = "demo"

        [[files.copy]]
        source = "shared"
        destination = "demo/shared"
        """,
        encoding="utf-8",
    )
    config = load_config(config_path)
    public_base = tmp_path / "public-base"
    export_folder(
        config=config,
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    public_head = _copy_tree(public_base, destination=tmp_path / "public-head")
    (public_head / "demo/shared/util.py").write_text("X = 2\n", encoding="utf-8")
    (public_head / "demo/shared/zed.py").write_text("Z = 2\n", encoding="utf-8")
    destination = _copy_tree(source_base, destination=tmp_path / "destination")

    def misplaced(
        self: PathMapper,
        public_path: str,
        *,
        action: ChangeAction = "modified",
        exported_source: str = "",
    ) -> str:
        del self, action, exported_source
        return f"stray/{public_path}"

    monkeypatch.setattr(PathMapper, "source_path", misplaced)

    with pytest.raises(
        ImportRequestError,
        match=(
            r"^Imported source tree does not reproduce the public change to: "
            r"demo/shared/util\.py, demo/shared/zed\.py$"
        ),
    ):
        _ = import_change_request(
            ImportRequest(
                config=config,
                public_base=public_base,
                public_head=public_head,
                source_base=source_base,
                destination=destination,
                merge_import=True,
            ),
        )
    assert (destination / "shared/util.py").read_text(encoding="utf-8") == "X = 1\n"
    assert not (destination / "stray/demo/shared/util.py").exists()


def test_merge_import_nested_root_copy_survives_reexport(tmp_path: Path):
    """Nested public metadata edits return to `.export` and ship again."""
    source_base = tmp_path / "source-base"
    package = source_base / "internal/demo"
    (package / "pkg").mkdir(parents=True)
    (package / "pkg/__init__.py").write_text("VALUE = 'source'\n", encoding="utf-8")
    (package / ".export/LICENSES").mkdir(parents=True)
    (package / ".export/LICENSES/README.md").write_text(
        "base license notice\n",
        encoding="utf-8",
    )
    (package / ".export/.github/workflows").mkdir(parents=True)
    (package / ".export/.github/workflows/ci.yml").write_text(
        "name: base\n",
        encoding="utf-8",
    )
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"
        globstar = "zero_or_more"

        [files]
        include = ["**"]
        exclude = [".export/**"]

        [[files.moves]]
        path = ""
        destination = "demo"

        [[files.copy]]
        source = "internal/demo/.export"
        destination = "."
        """,
        encoding="utf-8",
    )
    config = load_config(config_path)
    public_base = tmp_path / "public-base"
    export_folder(
        config=config,
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    public_head = _copy_tree(public_base, destination=tmp_path / "public-head")
    (public_head / "LICENSES/README.md").write_text(
        "public license notice\n",
        encoding="utf-8",
    )
    (public_head / ".github/workflows/ci.yml").write_text(
        "name: public\n",
        encoding="utf-8",
    )
    destination = _copy_tree(source_base, destination=tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=config,
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert {change.source for change in result.changes} == {
        "internal/demo/.export/.github/workflows/ci.yml",
        "internal/demo/.export/LICENSES/README.md",
    }
    reexported = tmp_path / "reexported"
    export_folder(
        config=config,
        source_ref=destination,
        destination=reexported,
        force=True,
    )
    assert (reexported / "LICENSES/README.md").read_text(encoding="utf-8") == (
        "public license notice\n"
    )
    assert (reexported / ".github/workflows/ci.yml").read_text(
        encoding="utf-8",
    ) == "name: public\n"


def test_import_filtered_copy_and_root_copy_survive_reexport(tmp_path: Path):
    """A filtered subtree copy owns only the public paths it actually matches."""
    source_base = tmp_path / "source-base"
    package = source_base / "internal/demo"
    (package / "pkg").mkdir(parents=True)
    (package / "pkg/__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / ".export/LICENSES").mkdir(parents=True)
    (package / ".export/LICENSES/Bar").write_text("root bar\n", encoding="utf-8")
    (source_base / "shared/licenses").mkdir(parents=True)
    (source_base / "shared/licenses/Foo").write_text(
        "dedicated foo\n",
        encoding="utf-8",
    )
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"
        globstar = "zero_or_more"

        [files]
        include = ["**"]
        exclude = [".export/**"]

        [[files.moves]]
        path = ""
        destination = "demo"

        [[files.copy]]
        source = "internal/demo/.export"
        destination = "."

        [[files.copy]]
        source = "shared/licenses"
        destination = "LICENSES"
        include = ["Foo*"]
        """,
        encoding="utf-8",
    )
    config = load_config(config_path)
    public_base = tmp_path / "public-base"
    export_folder(
        config=config,
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    public_head = _copy_tree(public_base, destination=tmp_path / "public-head")
    (public_head / "LICENSES/Bar").write_text("edited bar\n", encoding="utf-8")
    (public_head / "LICENSES/Foo").write_text("edited foo\n", encoding="utf-8")
    (public_head / "LICENSES/Baz").write_text("new root\n", encoding="utf-8")
    (public_head / "LICENSES/FooNew").write_text("new dedicated\n", encoding="utf-8")
    destination = _copy_tree(source_base, destination=tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=config,
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
        ),
    )

    assert {change.public: change.source for change in result.changes} == {
        "LICENSES/Bar": "internal/demo/.export/LICENSES/Bar",
        "LICENSES/Baz": "internal/demo/.export/LICENSES/Baz",
        "LICENSES/Foo": "shared/licenses/Foo",
        "LICENSES/FooNew": "shared/licenses/FooNew",
    }


def test_import_uses_forward_owner_for_overlapping_rules(tmp_path: Path):
    """Existing public files reverse to the exact producer recorded by export."""
    source_base = tmp_path / "source-base"
    package = source_base / "internal/demo"
    (package / "pkg").mkdir(parents=True)
    (package / "pkg/__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / ".export-a/docs").mkdir(parents=True)
    (package / ".export-a/docs/guide.md").write_text("root guide\n", encoding="utf-8")
    (package / ".export-a/typings").mkdir(parents=True)
    (package / ".export-a/typings/.gitkeep").write_text("", encoding="utf-8")
    (package / ".export-a/ONE.md").write_text("one\n", encoding="utf-8")
    (package / ".export-a/LINK").symlink_to("ONE.md")
    (package / ".export-b").mkdir()
    (package / ".export-b/TWO.md").write_text("two\n", encoding="utf-8")
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"
        globstar = "zero_or_more"

        [files]
        include = ["**"]
        exclude = [".export-a/**", ".export-b/**"]

        [[files.moves]]
        path = ""
        destination = "demo"

        [[files.moves]]
        path = "demo/docs"
        destination = "docs"

        [[files.relocated]]
        public = "typings"
        source = "shared/stubs"

        [[files.copy]]
        source = "internal/demo/.export-a"
        destination = "."

        [[files.copy]]
        source = "internal/demo/.export-b"
        destination = "."
        """,
        encoding="utf-8",
    )
    config = load_config(config_path)
    public_base = tmp_path / "public-base"
    export_folder(
        config=config,
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    public_head = _copy_tree(public_base, destination=tmp_path / "public-head")
    (public_head / "docs/guide.md").write_text("edited guide\n", encoding="utf-8")
    (public_head / "LINK").unlink()
    (public_head / "LINK").symlink_to("TWO.md")
    (public_head / "TWO.md").write_text("edited two\n", encoding="utf-8")
    (public_head / "typings/.gitkeep").unlink()
    destination = _copy_tree(source_base, destination=tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=config,
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
        ),
    )

    assert {change.public: change.source for change in result.changes} == {
        "LINK": "internal/demo/.export-a/LINK",
        "TWO.md": "internal/demo/.export-b/TWO.md",
        "docs/guide.md": "internal/demo/.export-a/docs/guide.md",
        "typings/.gitkeep": "internal/demo/.export-a/typings/.gitkeep",
    }
    assert not (destination / "internal/demo/.export-a/typings/.gitkeep").exists()
    imported_link = destination / "internal/demo/.export-a/LINK"
    assert imported_link.is_symlink()
    assert imported_link.readlink() == Path("TWO.md")
    assert not (imported_link.parent / imported_link.readlink()).exists()


@pytest.mark.parametrize("head_kind", ["file", "symlink"])
def test_import_rejects_directory_replacement_with_split_forward_owners(
    tmp_path: Path,
    *,
    head_kind: str,
) -> None:
    """A directory replacement cannot strand descendants at another owner.

    The public ``docs`` directory is assembled by a root copy, while a new
    ``docs`` leaf maps through the package's back-move. Collapsing descendant
    deletions before consulting the export manifest writes the new leaf to the
    package and leaves the copied guide behind, so re-export collides.
    """
    source_base = tmp_path / "source-base"
    package = source_base / "internal/demo"
    (package / "pkg").mkdir(parents=True)
    (package / "pkg/__init__.py").write_text("", encoding="utf-8")
    (package / "docs").mkdir()
    (package / "docs/local.md").write_text("local\n", encoding="utf-8")
    (package / ".export-a/docs").mkdir(parents=True)
    owner = package / ".export-a/docs/guide.md"
    owner.write_text("guide\n", encoding="utf-8")
    (package / "README.md").write_text("readme\n", encoding="utf-8")
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]
        exclude = [".export-a/**"]

        [[files.moves]]
        path = ""
        destination = "demo"

        [[files.moves]]
        path = "demo/docs"
        destination = "docs"

        [[files.copy]]
        source = "internal/demo/.export-a"
        destination = "."
        """,
        encoding="utf-8",
    )
    config = load_config(config_path)
    public_base = tmp_path / "public-base"
    export_folder(
        config=config,
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    public_head = _copy_tree(public_base, destination=tmp_path / "public-head")
    shutil.rmtree(public_head / "docs")
    if head_kind == "file":
        (public_head / "docs").write_text("replacement\n", encoding="utf-8")
    else:
        (public_head / "docs").symlink_to("README.md")
    destination = _copy_tree(source_base, destination=tmp_path / "destination")
    before = TreeSnapshot.from_root(destination)

    with pytest.raises(ImportRequestError, match="split forward owners"):
        import_change_request(
            ImportRequest(
                config=config,
                public_base=public_base,
                public_head=public_head,
                source_base=source_base,
                destination=destination,
            ),
        )

    assert TreeSnapshot.from_root(destination) == before
    assert owner.read_text(encoding="utf-8") == "guide\n"


@pytest.mark.parametrize("merge_import", [False, True])
@pytest.mark.parametrize("head_kind", ["file", "directory"])
def test_import_file_directory_transition(
    tmp_path: Path,
    *,
    merge_import: bool,
    head_kind: str,
) -> None:
    """Replacing a file with a directory, or vice versa, is one type change."""
    paths = _fixture(tmp_path)
    source_node = paths.source_base / "internal/demo/pkg/node"
    public_node = paths.public_base / "pkg/node"
    if head_kind == "file":
        (source_node / "child.txt").mkdir(parents=True)
        (source_node / "child.txt/value").write_text("old\n", encoding="utf-8")
        (public_node / "child.txt").mkdir(parents=True)
        (public_node / "child.txt/value").write_text("old\n", encoding="utf-8")
    else:
        source_node.write_text("old\n", encoding="utf-8")
        public_node.write_text("old\n", encoding="utf-8")

    public_head = _copy_tree(paths.public_base, destination=tmp_path / "public-head")
    head_node = public_head / "pkg/node"
    if head_kind == "file":
        shutil.rmtree(head_node)
        head_node.write_text("new\n", encoding="utf-8")
    else:
        head_node.unlink()
        head_node.mkdir()
        (head_node / "child.txt").write_text("new\n", encoding="utf-8")
    destination = _copy_tree(paths.source_base, destination=tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=merge_import,
        ),
    )

    imported = destination / "internal/demo/pkg/node"
    if head_kind == "file":
        assert imported.read_text(encoding="utf-8") == "new\n"
    else:
        assert (imported / "child.txt").read_text(encoding="utf-8") == "new\n"


def test_import_directory_to_symlink_does_not_write_through_during_rollback(
    tmp_path: Path,
) -> None:
    """A replaced directory's child deletion cannot traverse the new symlink."""
    source_base = tmp_path / "source-base"
    (source_base / "a").mkdir(parents=True)
    (source_base / "a/b").write_text("old\n", encoding="utf-8")
    (source_base / "target").mkdir()
    (source_base / "target/b").write_text("keep\n", encoding="utf-8")
    public_base = _copy_tree(source_base, destination=tmp_path / "public-base")
    public_head = _copy_tree(public_base, destination=tmp_path / "public-head")
    shutil.rmtree(public_head / "a")
    (public_head / "a").symlink_to("target")
    destination = _copy_tree(source_base, destination=tmp_path / "destination")
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = ""

        [files]
        include = ["**"]
        """,
        encoding="utf-8",
    )

    import_change_request(
        ImportRequest(
            config=load_config(config_path),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
        ),
    )

    imported = destination / "a"
    assert imported.is_symlink()
    assert imported.readlink() == Path("target")
    assert (destination / "target/b").read_text(encoding="utf-8") == "keep\n"


@pytest.mark.parametrize("merge_import", [False, True])
def test_import_symlink_to_directory_validates_after_ancestor_replacement(
    tmp_path: Path,
    *,
    merge_import: bool,
) -> None:
    """A planned directory replacement makes its new descendants safe.

    The original ``a`` symlink makes ``a/b`` unsafe during rollback capture,
    but the preceding type change replaces ``a`` with a real directory before
    writing that child. Validation must retain the real symlink escape guard
    while allowing this ordered transition.
    """
    source_base = tmp_path / "source-base"
    (source_base / "target").mkdir(parents=True)
    (source_base / "target/b").write_text("keep\n", encoding="utf-8")
    (source_base / "a").symlink_to("target")
    public_base = _copy_tree(source_base, destination=tmp_path / "public-base")
    public_head = _copy_tree(public_base, destination=tmp_path / "public-head")
    (public_head / "a").unlink()
    (public_head / "a").mkdir()
    (public_head / "a/b").write_text("incoming\n", encoding="utf-8")
    destination = _copy_tree(source_base, destination=tmp_path / "destination")
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = ""

        [files]
        include = ["**"]
        """,
        encoding="utf-8",
    )

    import_change_request(
        ImportRequest(
            config=load_config(config_path),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=merge_import,
        ),
    )

    imported = destination / "a"
    assert imported.is_dir()
    assert not imported.is_symlink()
    assert (imported / "b").read_text(encoding="utf-8") == "incoming\n"
    assert (destination / "target/b").read_text(encoding="utf-8") == "keep\n"


def test_merge_import_applies_mode_only_public_change(tmp_path: Path) -> None:
    """A byte-identical public chmod must reach the source checkout."""
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, destination=tmp_path / "public-head")
    (public_head / "pkg/module.py").chmod(0o755)
    destination = _copy_tree(paths.source_base, destination=tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [change.outcome for change in result.changes] == ["applied"]
    imported = destination / "internal/demo/pkg/module.py"
    assert stat.S_IMODE(imported.stat().st_mode) & stat.S_IXUSR


def test_merge_import_replaces_matching_symlink_with_regular_file(
    tmp_path: Path,
) -> None:
    """Equal referent bytes cannot hide a public symlink-to-file change."""
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, destination=tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    source_pkg = paths.source_base / "internal/demo/pkg"
    (source_pkg / "target.py").write_text(
        "from internal.demo import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    (source_pkg / "module.py").unlink()
    (source_pkg / "module.py").symlink_to("target.py")
    destination = _copy_tree(paths.source_base, destination=tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    imported = destination / "internal/demo/pkg/module.py"
    assert [change.outcome for change in result.changes] == ["applied"]
    assert imported.is_file()
    assert not imported.is_symlink()


@pytest.mark.parametrize("merge_import", [False, True])
def test_import_rejects_missing_public_head_without_mutation(
    tmp_path: Path,
    *,
    merge_import: bool,
) -> None:
    """A missing public checkout is invalid, not an empty desired tree."""
    paths = _fixture(tmp_path)
    destination = _copy_tree(paths.source_base, destination=tmp_path / "destination")
    before = TreeSnapshot.from_root(destination)

    with pytest.raises(ImportRequestError, match="Public head root"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=tmp_path / "missing-public-head",
                source_base=paths.source_base,
                destination=destination,
                merge_import=merge_import,
            ),
        )

    assert TreeSnapshot.from_root(destination) == before


def test_tree_snapshot_fails_closed_on_walk_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable subtree cannot masquerade as deleted public files."""
    root = tmp_path / "public-head"
    root.mkdir()

    monkeypatch.setattr("copybarista.import_request.walk", _failed_walk)

    with pytest.raises(ImportRequestError, match="Cannot snapshot tree"):
        TreeSnapshot.from_root(root)


def test_import_new_identity_path_ignores_unmatched_filtered_root_copy(
    tmp_path: Path,
) -> None:
    """A filtered root copy cannot reserve unrelated public root paths."""
    source_base = tmp_path / "source-base"
    (source_base / "pkg").mkdir(parents=True)
    (source_base / "pkg/module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source_base / "shared/docs").mkdir(parents=True)
    (source_base / "shared/docs/README.md").write_text(
        "copied readme\n",
        encoding="utf-8",
    )
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = ""

        [files]
        include = ["**"]

        [[files.moves]]
        path = "pkg"
        destination = "renamed"

        [[files.copy]]
        source = "shared/docs"
        destination = "."
        include = ["README*"]
        """,
        encoding="utf-8",
    )
    config = load_config(config_path)
    public_base = tmp_path / "public-base"
    export_folder(
        config=config,
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    public_head = _copy_tree(public_base, destination=tmp_path / "public-head")
    (public_head / "new.txt").write_text("new\n", encoding="utf-8")
    destination = _copy_tree(source_base, destination=tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=config,
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
        ),
    )

    assert [(change.public, change.source) for change in result.changes] == [
        ("new.txt", "new.txt"),
    ]
    assert (destination / "new.txt").read_text(encoding="utf-8") == "new\n"


def test_capture_originals_discards_partial_backup_on_validation_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed capture must remove backups created for earlier paths."""
    destination = tmp_path / "destination"
    destination.mkdir()
    (destination / "good.txt").write_text("good\n", encoding="utf-8")
    (destination / "link").symlink_to(".")
    backup_root = tmp_path / "backup"

    def make_backup(*, prefix: str) -> str:
        assert prefix == "copybarista-import-backup-"
        backup_root.mkdir()
        return str(backup_root)

    monkeypatch.setattr(tempfile, "mkdtemp", make_backup)
    changes = (
        ImportChange(public="good.txt", source="good.txt", action="modified"),
        ImportChange(public="bad.txt", source="link/bad.txt", action="created"),
    )

    with pytest.raises(ImportRequestError, match="escapes destination"):
        _capture_originals(destination=destination, changes=changes)

    assert not backup_root.exists()


def test_reverse_moves_is_pointwise_inverse_of_move_sequence():
    """`reverse_file_moves` is the exact left inverse of `MoveSequence` per path.

    Every source-relative path the ordered moves place must round-trip: forward
    through `MoveSequence`, back through `reverse_file_moves`, recovering the input
    and reporting that a move matched. Ordering matters -- the back-move for
    ``pkg/README.md`` runs after the whole-tree move forward, so its inverse must
    run first, or a package README would reverse to the wrong prefix-space path.
    """
    moves = (
        FileMove(path="", destination="demo"),
        FileMove(path="demo/README.md", destination="README.md"),
        FileMove(path="demo/docs", destination="docs"),
    )
    sequence = MoveSequence(moves=moves)
    for source_relative in (
        "pkg/module.py",
        "README.md",
        "docs/guide.md",
        "docs/nested/deep.md",
    ):
        public = sequence.destination_path(source_relative)
        recovered, moved = reverse_file_moves(public, moves)
        assert moved
        assert recovered == source_relative


def test_relocate_path_andreverse_relocation_are_inverses():
    """The shared forward/reverse relocation helpers round-trip every case.

    `_relocate_path` is the single forward rule for both `files.moves` and `move`
    transforms; `reverse_relocation` inverts it. Exact match, subtree, whole-tree
    prefix, and a non-matching path must all round-trip (the last reporting no
    match), guarding the two collapsed appliers against divergence.
    """
    cases = (
        ("src", "src", "dst"),
        ("pkg/deep/mod.py", "pkg", "dst"),
        ("anything/x", "", "prefix"),
    )
    for path, source, destination in cases:
        forward = _relocate_path(path, source=source, destination=destination)
        recovered = reverse_relocation(forward, source=source, destination=destination)
        assert recovered == path
    # A path the move does not touch: forward leaves it, reverse reports no match.
    assert _relocate_path("other/x", source="pkg", destination="dst") == "other/x"
    assert reverse_relocation("other/x", source="pkg", destination="dst") is None


def test_reverse_moves_leaves_unmoved_path_untouched():
    """A path no move places round-trips unchanged and reports `moved=False`.

    Mirrors Copybara's unmatched ``core.move``: an out-of-prefix repo-root path
    (a ``typings/brotli`` class file) is not relocated, so its reverse is the
    identity and the caller keeps it at its shared source/public path.
    """
    moves = (FileMove(path="", destination="demo"),)
    # The whole-tree move places every path, so use a config where only a subtree
    # is captured: a bare back-move with no whole-tree move leaves siblings alone.
    partial = (FileMove(path="docs", destination="public_docs"),)
    recovered, moved = reverse_file_moves("typings/brotli/__init__.pyi", partial)
    assert recovered == "typings/brotli/__init__.pyi"
    assert not moved
    # The whole-tree move, by contrast, captures everything.
    _, moved_all = reverse_file_moves("demo/x.py", moves)
    assert moved_all


def test_reverse_moves_exactly_inverts_forward_placement(tmp_path: Path):
    """Reverse import inverts the ordered `[[files.moves]]` placement exactly.

    Forward export nests the tree under a prefix then lifts back-moved subtrees
    to the root; the importer must undo that same sequence in reverse order so a
    public path maps to precisely the source it came from. A back-moved subtree
    (``docs/``), a package file that keeps the prefix (``pkg/module.py``), and a
    root-level back-moved file (``README.md``) each round-trip to their source
    location, and the whole-tree move applied to a package path reverses to the
    source-root-relative path -- never the buried prefix-space path.
    """
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[files.moves]]
        path = ""
        destination = "demo"

        [[files.moves]]
        path = "demo/README.md"
        destination = "README.md"

        [[files.moves]]
        path = "demo/docs"
        destination = "docs"
        """,
        encoding="utf-8",
    )

    mapper = PathMapper(config=load_config(config))

    # Whole-tree move reverses a prefix-space package path to source root.
    assert mapper.source_path("demo/pkg/module.py") == ("internal/demo/pkg/module.py")
    # Root-level back-move reverses to the source root, not `demo/README.md`.
    assert mapper.source_path("README.md") == "internal/demo/README.md"
    # Subtree back-move reverses each nested child to the source root.
    assert mapper.source_path("docs/guide.md") == "internal/demo/docs/guide.md"


def test_import_rejects_generated_file_destination(tmp_path: Path):
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[files.write]]
        path = "demo/lib/web/__init__.py"
        content = ""
        """,
        encoding="utf-8",
    )

    mapper = PathMapper(config=load_config(config))

    with pytest.raises(ImportRequestError, match="unmapped"):
        mapper.source_path("demo/lib/web/__init__.py")


@pytest.mark.parametrize("merge_import", [False, True])
@pytest.mark.parametrize(
    ("edit", "message"),
    [
        ('\n[pyproject]\nbase = "other.toml"\n', r"\[pyproject\]"),
        ("\nbroken = [\n", "Cannot parse"),
    ],
)
def test_import_rejects_a_public_pyproject_it_cannot_fold(
    tmp_path: Path,
    merge_import: bool,
    edit: str,
    message: str,
):
    source_base, config, public_base = _pyproject_import_fixture(tmp_path)
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    pyproject = public_head / "pyproject.toml"
    pyproject.write_text(pyproject.read_text(encoding="utf-8") + edit, encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    with pytest.raises(ImportRequestError, match=message):
        import_change_request(
            ImportRequest(
                config=load_config(config),
                public_base=public_base,
                public_head=public_head,
                source_base=source_base,
                destination=destination,
                merge_import=merge_import,
            ),
        )


def _pyproject_import_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Return a source checkout, its config, and its export, rendering a pyproject."""
    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/module.py").write_text(
        "V = 1\n",
        encoding="utf-8",
    )
    (source_base / "pyproject.toml").write_text("b = 1\n", encoding="utf-8")
    (source_base / "internal/demo/pyproject.delta.toml").write_text(
        'b = 2\n\n[pyproject]\nbase = "pyproject.toml"\n',
        encoding="utf-8",
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        '[workflow]\nname = "demo"\nmode = "squash"\nsource_root = "internal/demo"\n'
        '\n[files]\ninclude = ["**"]\n'
        '\n[files.pyproject]\ndelta = "internal/demo/pyproject.delta.toml"\n',
        encoding="utf-8",
    )
    public_base = tmp_path / "public-base"
    export_folder(
        config=load_config(config),
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    return source_base, config, public_base


def test_merge_import_folds_an_edit_onto_a_hand_formatted_public_base(tmp_path: Path):
    """A public base that differs from the render only in spelling is not drift.

    A hand-formatted contribution keeps its spelling on public ``main`` until the
    next export re-renders it, so the next edit beside it must still fold.
    """
    source_base, config, rendered = _pyproject_import_fixture(tmp_path)
    public_base = _copy_tree(rendered, tmp_path / "public-base-spelled")
    (public_base / "pyproject.toml").write_text("b   =   2\n", encoding="utf-8")
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pyproject.toml").write_text("b   =   3\n", encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [c.outcome for c in result.changes] == ["applied"]
    delta = (destination / "internal/demo/pyproject.delta.toml").read_text()
    assert tomllib.loads(delta)["b"] == 3
    assert delta == 'b   =   3\n\n[pyproject]\nbase = "pyproject.toml"\n'


def test_merge_import_keeps_a_comment_the_source_moved(tmp_path: Path):
    """Source drift that only moves a comment between keys is still drift.

    The same comment text on another key compares equal as content and as a list
    of comments, so the public head used to overwrite the move.
    """
    source_base, config, _ = _pyproject_import_fixture(tmp_path)
    (source_base / "pyproject.toml").write_text(
        "# Note.\na = 1\nc = 1\nd = 1\nb = 1\n",
        encoding="utf-8",
    )
    public_base = tmp_path / "public-base-noted"
    export_folder(
        config=load_config(config),
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    (source_base / "pyproject.toml").write_text(
        "a = 1\n# Note.\nc = 1\nd = 1\nb = 1\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    rendered = (public_base / "pyproject.toml").read_text(encoding="utf-8")
    (public_head / "pyproject.toml").write_text(
        rendered.replace("b = 2", "b = 3"),
        encoding="utf-8",
    )
    destination = _copy_tree(source_base, tmp_path / "destination")

    _ = import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    source = PyprojectSource.load(
        destination / "internal/demo/pyproject.delta.toml",
        source_ref=destination,
    )
    assert source.render() == "a = 1\n# Note.\nc = 1\nd = 1\nb = 3\n"


def test_import_verify_rejects_a_fold_that_drops_a_comment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verification is the last line: a lost comment must fail it, not ship."""
    source_base, config, public_base = _pyproject_import_fixture(tmp_path)
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pyproject.toml").write_text("b = 2\n# Why b.\n", encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")
    fold = PyprojectSource.fold

    def lossy_fold(self: PyprojectSource, public: str) -> str:
        return fold(self, public.replace("# Why b.\n", ""))

    monkeypatch.setattr(PyprojectSource, "fold", lossy_fold)

    with pytest.raises(ImportRequestError, match="does not reproduce public head"):
        _ = import_change_request(
            ImportRequest(
                config=load_config(config),
                public_base=public_base,
                public_head=public_head,
                source_base=source_base,
                destination=destination,
            ),
        )


def test_strict_import_accepts_a_hand_formatted_public_base(tmp_path: Path):
    """The public base check compares the render as the head check does: by content."""
    source_base, config, rendered = _pyproject_import_fixture(tmp_path)
    public_base = _copy_tree(rendered, tmp_path / "public-base-spelled")
    (public_base / "pyproject.toml").write_text("b   =   2\n", encoding="utf-8")
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pyproject.toml").write_text("b   =   3\n", encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
        ),
    )

    assert [c.outcome for c in result.changes] == ["applied"]
    delta = (destination / "internal/demo/pyproject.delta.toml").read_text()
    assert tomllib.loads(delta)["b"] == 3


@pytest.mark.parametrize(
    ("source", "public", "expected"),
    [
        # The source's comment beside the edited key: lines merge would conflict.
        ("# New.\nb = 1\nc = 1\n", "b = 3\nc = 1\n", "# New.\nb = 3\nc = 1\n"),
        # The source's new key beside the edited one.
        ("b = 1\nn = 0\nc = 1\n", "b = 3\nc = 1\n", "b = 3\nn = 0\nc = 1\n"),
    ],
)
def test_merge_import_applies_a_value_edit_past_source_drift(
    tmp_path: Path,
    source: str,
    public: str,
    expected: str,
):
    """The public edit is merged by key, so source drift beside it never conflicts."""
    source_base, config, public_base = _pyproject_drift_fixture(tmp_path, drift=source)
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pyproject.toml").write_text(public, encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [c.outcome for c in result.changes] == ["merged"]
    rendered = PyprojectSource.load(
        destination / "internal/demo/pyproject.delta.toml",
        source_ref=destination,
    )
    assert rendered.render() == expected


@pytest.mark.parametrize(
    ("source", "public", "match"),
    [
        # Both sides changed one value.
        ("b = 4\nc = 1\n", "b = 3\nc = 1\n", "conflicts"),
        # The public edit touches a key the source deleted.
        ("c = 1\n", "b = 3\nc = 1\n", "conflicts"),
        # A comment edit is the contributor's own, drift or not.
        (
            "# New.\nb = 1\nc = 1\n",
            "b = 1\n# Mine.\nc = 1\n",
            "comments are maintained",
        ),
    ],
)
def test_merge_import_refuses_an_edit_the_source_drift_overlaps(
    tmp_path: Path,
    source: str,
    public: str,
    match: str,
):
    source_base, config, public_base = _pyproject_drift_fixture(tmp_path, drift=source)
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pyproject.toml").write_text(public, encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    with pytest.raises(ImportRequestError, match=match):
        _ = import_change_request(
            ImportRequest(
                config=load_config(config),
                public_base=public_base,
                public_head=public_head,
                source_base=source_base,
                destination=destination,
                merge_import=True,
            ),
        )


def _pyproject_drift_fixture(tmp_path: Path, *, drift: str) -> tuple[Path, Path, Path]:
    r"""Return a source exported as ``b = 1\\nc = 1``, then drifted to ``drift``."""
    source_base, config, _ = _pyproject_import_fixture(tmp_path)
    (source_base / "internal/demo/pyproject.delta.toml").write_text(
        '[pyproject]\nbase = "pyproject.toml"\n',
        encoding="utf-8",
    )
    (source_base / "pyproject.toml").write_text("b = 1\nc = 1\n", encoding="utf-8")
    public_base = tmp_path / "public-base-drift"
    export_folder(
        config=load_config(config),
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    (source_base / "pyproject.toml").write_text(drift, encoding="utf-8")
    return source_base, config, public_base


def test_merge_import_checks_code_beside_a_rendered_pyproject_as_text(tmp_path: Path):
    """Only the rendered ``pyproject.toml`` is compared by key; code is not TOML."""
    source_base, config, public_base = _pyproject_import_fixture(tmp_path)
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text("V = [\n", encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    _ = import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == "V = [\n"


def test_merge_import_rejects_a_comment_only_public_edit(tmp_path: Path):
    """Comments are the source repository's: an edit to one fails the import."""
    source_base, config, public_base = _pyproject_import_fixture(tmp_path)
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pyproject.toml").write_text("# Why b.\nb = 2\n", encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    with pytest.raises(ImportRequestError, match="comments are maintained"):
        _ = import_change_request(
            ImportRequest(
                config=load_config(config),
                public_base=public_base,
                public_head=public_head,
                source_base=source_base,
                destination=destination,
                merge_import=True,
            ),
        )


@pytest.mark.parametrize("source", ["internal/demo/.export", "./internal/demo/.export"])
def test_path_mapper_never_maps_a_public_path_onto_the_delta(source: str):
    """However a copy spells its source, a public file never lands on the delta."""
    # The selection moves everything under ``pkg/``, so only the root copy can claim
    # a public file at the root.
    raw: dict[str, object] = {
        "workflow": {"source_root": "internal/demo"},
        "files": {
            "include": ["**"],
            "exclude": [".export/**"],
            "moves": [{"path": "", "destination": "pkg"}],
            "copy": [{"source": source, "destination": "."}],
            "pyproject": {"delta": "internal/demo/.export/pyproject.delta.toml"},
        },
    }
    mapper = PathMapper(config=parse_config(raw))

    with pytest.raises(ImportRequestError, match="excluded or unmapped"):
        _ = mapper.source_path("pyproject.delta.toml", action="created")


@pytest.mark.parametrize("action", ["edit", "add"])
def test_import_rejects_a_public_write_to_the_delta(tmp_path: Path, action: str):
    """The delta never ships, so a public file the selection maps onto it is forged."""
    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/module.py").write_text("V = 1\n")
    (source_base / "pyproject.toml").write_text("b = 1\n")
    (source_base / "internal/demo/pyproject.delta.toml").write_text(
        'b = 2\n\n[pyproject]\nbase = "pyproject.toml"\n',
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        '[workflow]\nname = "demo"\nmode = "squash"\nsource_root = "internal/demo"\n'
        '\n[files]\ninclude = ["**"]\n'
        '\n[files.pyproject]\ndelta = "internal/demo/pyproject.delta.toml"\n',
    )
    public_base = tmp_path / "public-base"
    export_folder(
        config=load_config(config),
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pyproject.delta.toml").write_text("b = 9\n")
    if action == "edit":
        (public_base / "pyproject.delta.toml").write_text("")
    destination = _copy_tree(source_base, tmp_path / "destination")

    with pytest.raises(ImportRequestError, match=r"pyproject\.delta\.toml"):
        import_change_request(
            ImportRequest(
                config=load_config(config),
                public_base=public_base,
                public_head=public_head,
                source_base=source_base,
                destination=destination,
                merge_import=True,
            ),
        )
    assert "b = 2" in (destination / "internal/demo/pyproject.delta.toml").read_text()


@pytest.mark.parametrize("merge_import", [False, True])
def test_import_folds_a_public_pyproject_edit_into_its_delta(
    tmp_path: Path,
    merge_import: bool,
):
    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/module.py").write_text(
        "V = 1\n",
        encoding="utf-8",
    )
    (source_base / "pyproject.toml").write_text(
        'deps = [\n    "x",\n]\nb = 1\n',
        encoding="utf-8",
    )
    delta = source_base / "internal/demo/pyproject.delta.toml"
    delta.write_text(
        'b = 2\n\n[pyproject]\nbase = "pyproject.toml"\n',
        encoding="utf-8",
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [files.pyproject]
        delta = "internal/demo/pyproject.delta.toml"
        """,
        encoding="utf-8",
    )
    public_base = tmp_path / "public-base"
    export_folder(
        config=load_config(config),
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    assert (public_base / "pyproject.toml").read_text(encoding="utf-8") == (
        'deps = [\n    "x",\n]\nb = 2\n'
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    # Hand-formatted: a fold renders its own spelling, so strict verification
    # must compare this file by content, not bytes.
    (public_head / "pyproject.toml").write_text(
        'deps = [\n    "x",\n    "y",\n]\nb   =   3\n',
        encoding="utf-8",
    )
    destination = _copy_tree(source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=merge_import,
        ),
    )

    assert [(c.public, c.source) for c in result.changes] == [
        ("pyproject.toml", "internal/demo/pyproject.delta.toml"),
    ]
    assert (destination / "pyproject.toml").read_text(encoding="utf-8") == (
        'deps = [\n    "x",\n]\nb = 1\n'
    )
    assert not (destination / "internal/demo/pyproject.toml").exists()
    reexport = tmp_path / "reexport"
    export_folder(
        config=load_config(config),
        source_ref=destination,
        destination=reexport,
        force=True,
    )
    assert tomllib.loads((reexport / "pyproject.toml").read_text()) == tomllib.loads(
        (public_head / "pyproject.toml").read_text(),
    )


def test_import_public_edit_maps_moved_path_to_original_source(tmp_path: Path):
    source_base = tmp_path / "source-base"
    moved_source = source_base / "internal/demo/_stubs/pkg"
    moved_source.mkdir(parents=True)
    (moved_source / "__init__.py").write_text("VALUE = 'base'\n", encoding="utf-8")

    public_base = tmp_path / "public-base"
    public_pkg = public_base / "pkg"
    public_pkg.mkdir(parents=True)
    (public_pkg / "__init__.py").write_text("VALUE = 'base'\n", encoding="utf-8")

    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/__init__.py").write_text("VALUE = 'head'\n", encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "move"
        path = "_stubs/pkg"
        destination = "pkg"
        """,
        encoding="utf-8",
    )

    result = import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
        ),
    )

    assert [(change.public, change.source) for change in result.changes] == [
        ("pkg/__init__.py", "internal/demo/_stubs/pkg/__init__.py"),
    ]
    assert (destination / "internal/demo/_stubs/pkg/__init__.py").read_text(
        encoding="utf-8",
    ) == "VALUE = 'head'\n"
    assert not (destination / "internal/demo/pkg/__init__.py").exists()


def test_import_created_and_deleted_files(tmp_path: Path):
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    new_file = public_head / "pkg/new.py"
    new_file.write_text("VALUE = 'new'\n", encoding="utf-8")
    new_file.chmod(0o755)
    (public_head / "README.md").unlink()
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
        ),
    )

    assert [(change.public, change.action) for change in result.changes] == [
        ("README.md", "deleted"),
        ("pkg/new.py", "created"),
    ]
    assert not (destination / "internal/demo/README.md").exists()
    imported = destination / "internal/demo/pkg/new.py"
    assert imported.is_file()
    assert stat.S_IMODE(imported.stat().st_mode) & stat.S_IXUSR


def test_import_rolls_back_when_final_verification_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'changed'\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")
    original = (destination / "internal/demo/pkg/module.py").read_text(encoding="utf-8")

    def fail_check(self: ChangeRequestImporter) -> None:
        del self
        raise ImportRequestError("forced verification failure")

    monkeypatch.setattr(ChangeRequestImporter, "_check_public_head", fail_check)

    with pytest.raises(ImportRequestError, match="forced"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=destination,
            ),
        )

    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == original


def test_import_rollback_removes_shared_new_parent_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollback removes one shared parent created for multiple new files."""
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, destination=tmp_path / "public-head")
    created = public_head / "pkg/generated"
    created.mkdir()
    (created / "one.py").write_text("ONE = 1\n", encoding="utf-8")
    (created / "two.py").write_text("TWO = 2\n", encoding="utf-8")
    destination = _copy_tree(paths.source_base, destination=tmp_path / "destination")

    def fail_check(self: ChangeRequestImporter) -> None:
        del self
        raise ImportRequestError("forced verification failure")

    monkeypatch.setattr(ChangeRequestImporter, "_check_public_head", fail_check)

    with pytest.raises(ImportRequestError, match="forced"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=destination,
            ),
        )

    assert (destination / "internal/demo/pkg").is_dir()
    assert not (destination / "internal/demo/pkg/generated").exists()


def test_import_rejects_symlink_ancestor_in_destination(tmp_path: Path):
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'changed'\n",
        encoding="utf-8",
    )
    destination = tmp_path / "destination"
    (destination / "internal").mkdir(parents=True)
    escape = tmp_path / "escape"
    escape.mkdir()
    (destination / "internal/demo").symlink_to(escape, target_is_directory=True)

    with pytest.raises(ImportRequestError, match="escapes destination"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=destination,
            ),
        )

    assert not (escape / "pkg/module.py").exists()


def test_import_rejects_vcs_metadata_destination(tmp_path: Path):
    paths = _fixture(tmp_path)
    destination = tmp_path / "repo" / ".git"
    destination.mkdir(parents=True)

    with pytest.raises(ImportRequestError, match="VCS metadata"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=paths.public_base,
                source_base=paths.source_base,
                destination=destination,
            ),
        )


def test_import_rejects_ambiguous_added_exported_text(tmp_path: Path):
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\n"
        "MESSAGE = 'from copybarista.public appears in public docs'\n",
        encoding="utf-8",
    )

    with pytest.raises(ImportRequestError, match="adds exported replacement"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=_copy_tree(paths.source_base, tmp_path / "destination"),
            ),
        )


def test_import_rejects_source_base_with_natural_exported_text(tmp_path: Path):
    paths = _fixture(tmp_path)
    source_file = paths.source_base / "internal/demo/pkg/module.py"
    source_file.write_text(
        "from internal.demo import api\n"
        "MESSAGE = 'from copybarista.public appears naturally'\n",
        encoding="utf-8",
    )
    public_base = _copy_tree(paths.public_base, tmp_path / "public-base-natural")
    (public_base / "pkg/module.py").write_text(
        "from copybarista.public import api\n"
        "MESSAGE = 'from copybarista.public appears naturally'\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\n"
        "MESSAGE = 'from copybarista.public still appears naturally'\n",
        encoding="utf-8",
    )

    with pytest.raises(ImportRequestError, match="already contains"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=_copy_tree(paths.source_base, tmp_path / "destination"),
            ),
        )


def test_import_explicit_reversal_allows_natural_exported_text(tmp_path: Path):
    paths = _fixture(tmp_path)
    config = tmp_path / "copy-explicit-reverse.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]
        exclude = ["private.txt"]

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "from internal.demo"
        after = "from copybarista.public"
        reverse_before = "from copybarista.public import"
        reverse_after = "from internal.demo import"
        """,
        encoding="utf-8",
    )
    source_file = paths.source_base / "internal/demo/pkg/module.py"
    source_file.write_text(
        "from internal.demo import api\n"
        "MESSAGE = 'from copybarista.public appears naturally'\n",
        encoding="utf-8",
    )
    public_base = _copy_tree(paths.public_base, tmp_path / "public-base-natural")
    (public_base / "pkg/module.py").write_text(
        "from copybarista.public import api\n"
        "MESSAGE = 'from copybarista.public appears naturally'\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\n"
        "MESSAGE = 'from copybarista.public still appears naturally'\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            verify=False,
        ),
    )

    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == (
        "from internal.demo import api\n"
        "MESSAGE = 'from copybarista.public still appears naturally'\n"
    )


@pytest.mark.cli_python_subprocess
def test_import_reverses_a_module_replace_in_every_spelling(tmp_path: Path):
    """A ``module = true`` rule reverses the leaf form and the dotted form alike."""
    source_base = tmp_path / "source-base"
    source_project = source_base / "internal/demo"
    (source_project / "pkg").mkdir(parents=True)
    source_body = (
        "from internal.lib import userdirs\n"
        "from internal.lib.userdirs import data_dir\n"
        "VALUE = 'base'\n"
    )
    (source_project / "pkg/module.py").write_text(source_body, encoding="utf-8")
    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    public_body = (
        "from demo.lib import userdirs\n"
        "from demo.lib.userdirs import data_dir\n"
        "VALUE = 'base'\n"
    )
    (public_base / "pkg/module.py").write_text(public_body, encoding="utf-8")
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        public_body.replace("'base'", "'head'"),
        encoding="utf-8",
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "internal.lib.userdirs"
        after = "demo.lib.userdirs"
        module = true
        """,
        encoding="utf-8",
    )
    destination = _copy_tree(source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
        ),
    )

    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == source_body.replace("'base'", "'head'")


@pytest.mark.cli_python_subprocess
def test_import_reverse_replace_leaves_imports_isort_clean(tmp_path: Path):
    """Invariant: importing a public change must not pollute source with lint.

    Violations. A namespace ``replace`` is pure text substitution that preserves
    physical line order, so a public file whose imports are sorted under the *public*
    namespace can land unsorted under the *internal* namespace whenever the two
    namespaces sort their import groups differently. The import must re-apply
    ``ruff_format`` (isort) on the reversed source form so the written file is isort-
    clean.

        The fixture mirrors the real inversion: a public ``pub.lib`` member sorts
        before ``pub.providers``, but after the reverse rewrite the corresponding
        source members are a shallow package and a deeper one whose alphabetical
        order flips, so the public ordering is wrong under the source namespace.
    """
    source_base = tmp_path / "source-base"
    source_project = source_base / "internal/demo"
    (source_project / "pkg").mkdir(parents=True)
    # Source form: ``shallow.lib`` must sort AFTER ``deep.pkg`` (s > d), so the
    # isort-clean source orders providers first, lib second.
    (source_project / "pkg/module.py").write_text(
        "from deep.pkg.providers import client\n"
        "from shallow.lib import util\n"
        "\n"
        "VALUE = (client, util)\n",
        encoding="utf-8",
    )

    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    # Public form: ``pub.lib`` sorts BEFORE ``pub.providers`` (l < p): lib first.
    public_body = (
        "from pub.lib import util\n"
        "from pub.providers import client\n"
        "\n"
        "VALUE = (client, util)\n"
    )
    (public_base / "pkg/module.py").write_text(public_body, encoding="utf-8")

    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        public_body.replace("'base'", "'head'") + "EXTRA = 1\n",
        encoding="utf-8",
    )

    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "from shallow.lib"
        after = "from pub.lib"

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "from deep.pkg.providers"
        after = "from pub.providers"

        [[transform]]
        type = "ruff_format"
        path = "pkg/module.py"
        """,
        encoding="utf-8",
    )

    destination = _copy_tree(source_base, tmp_path / "destination")
    # The source tree's ruff config drives isort grouping; enable it so the
    # post-import reformat re-sorts under the source namespace.
    (destination / "pyproject.toml").write_text(
        '[tool.ruff.lint]\nselect = ["I"]\n',
        encoding="utf-8",
    )
    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            verify=False,
        ),
    )

    written = (destination / "internal/demo/pkg/module.py").read_text(encoding="utf-8")
    # The reversed imports must be re-sorted into source-namespace order
    # (providers before lib), not left in public order (lib before providers).
    assert written.index("from deep.pkg.providers") < written.index(
        "from shallow.lib",
    ), f"imports left unsorted under source namespace:\n{written}"

    # Same invariant must hold on the merge-import path, which writes through a
    # separate three-way-merge branch.
    merge_dest = _copy_tree(source_base, tmp_path / "merge-destination")
    (merge_dest / "pyproject.toml").write_text(
        '[tool.ruff.lint]\nselect = ["I"]\n',
        encoding="utf-8",
    )
    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=merge_dest,
            merge_import=True,
            verify=False,
        ),
    )
    merged = (merge_dest / "internal/demo/pkg/module.py").read_text(encoding="utf-8")
    assert merged.index("from deep.pkg.providers") < merged.index("from shallow.lib"), (
        f"merge import left imports unsorted under source namespace:\n{merged}"
    )


@pytest.mark.cli_python_subprocess
def test_import_reformats_with_whole_tree_ruff_format_path(tmp_path: Path):
    """A whole-tree ``ruff_format`` (``path = "."``) reformats imported files.

    Every shipped config declares ``ruff_format`` with ``path = "."`` (format the
    whole staged tree), not a per-file glob. The post-import reformat must treat
    that whole-tree marker as matching every reversed file; otherwise it never
    runs and a namespace reversal that reorders import groups lands unsorted,
    tripping ``I001`` in the import PR (the wesearch s2 import regression).
    """
    source_base = tmp_path / "source-base"
    source_project = source_base / "internal/demo"
    (source_project / "pkg").mkdir(parents=True)
    (source_project / "pkg/module.py").write_text(
        "from deep.pkg.providers import client\n"
        "from shallow.lib import util\n"
        "\n"
        "VALUE = (client, util)\n",
        encoding="utf-8",
    )
    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    public_body = (
        "from pub.lib import util\n"
        "from pub.providers import client\n"
        "\n"
        "VALUE = (client, util)\n"
    )
    (public_base / "pkg/module.py").write_text(public_body, encoding="utf-8")
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        public_body + "EXTRA = 1\n",
        encoding="utf-8",
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "from shallow.lib"
        after = "from pub.lib"

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "from deep.pkg.providers"
        after = "from pub.providers"

        [[transform]]
        type = "ruff_format"
        path = "."
        """,
        encoding="utf-8",
    )
    destination = _copy_tree(source_base, tmp_path / "destination")
    (destination / "pyproject.toml").write_text(
        '[tool.ruff.lint]\nselect = ["I"]\n',
        encoding="utf-8",
    )

    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            verify=False,
        ),
    )

    written = (destination / "internal/demo/pkg/module.py").read_text(encoding="utf-8")
    assert written.index("from deep.pkg.providers") < written.index(
        "from shallow.lib",
    ), f"whole-tree ruff_format did not reformat imported file:\n{written}"


@pytest.mark.cli_python_subprocess
def test_merge_import_carries_a_public_line_the_source_namespace_wraps(tmp_path: Path):
    """A public line that fits, but not under the longer source name, still imports.

    The import re-runs ruff on the reversed source, which wraps the line and adds a
    trailing comma; the re-export keeps that wrapping. priml #584 failed this way.
    """
    source_base = tmp_path / "source-base"
    (source_base / "pkg").mkdir(parents=True)
    (source_base / "pkg/module.py").write_text("VALUE = 1\n", encoding="utf-8")
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = ""

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "from internal.pub."
        after = "from pub."
        required = false

        [[transform]]
        type = "ruff_format"
        path = "."
        """,
        encoding="utf-8",
    )
    config = load_config(config_path)
    public_base = tmp_path / "public-base"
    export_folder(
        config=config,
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    line = (
        "from pub.baselines.oscillator.hidden import "
        "HiddenData, HiddenDomain, LibraryShooting"
    )
    assert len(line) <= 88 < len(line) + len("internal.")
    public_head = _copy_tree(public_base, destination=tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        f"{line}\n\nVALUE = (HiddenData, HiddenDomain, LibraryShooting)\n",
        encoding="utf-8",
    )
    destination = _copy_tree(source_base, destination=tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=config,
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert (destination / "pkg/module.py").read_text(encoding="utf-8") == (
        "from internal.pub.baselines.oscillator.hidden import (\n"
        "    HiddenData,\n"
        "    HiddenDomain,\n"
        "    LibraryShooting,\n"
        ")\n"
        "\n"
        "VALUE = (HiddenData, HiddenDomain, LibraryShooting)\n"
    )


@pytest.mark.cli_python_subprocess
def test_import_leaves_json_untouched_under_whole_tree_ruff_format(tmp_path: Path):
    """A whole-tree ``ruff_format`` never rewrites an imported JSON file.

    Forward, ``ruff format .`` walks only Python sources. The post-import reformat
    names each file, which bypasses that walk, so ruff parsed a JSON object as a
    Python dict and added trailing commas no JSON parser accepts (priml's etth1
    ``results/local_cpu.json``).
    """
    source_base = tmp_path / "source-base"
    (source_base / "internal/demo").mkdir(parents=True)
    (source_base / "internal/demo/module.py").write_text(
        "VALUE = 1\n",
        encoding="utf-8",
    )
    public_base = tmp_path / "public-base"
    public_base.mkdir()
    (public_base / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    body = '{\n  "losses": [\n    0.5,\n    0.25\n  ],\n  "equal": true\n}\n'
    (public_head / "result.json").write_text(body, encoding="utf-8")
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "ruff_format"
        path = "."
        """,
        encoding="utf-8",
    )
    destination = _copy_tree(source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            verify=False,
        ),
    )

    assert (destination / "internal/demo/result.json").read_text(
        encoding="utf-8",
    ) == body


@pytest.mark.parametrize(
    ("ruff_path", "public_path", "expected"),
    [
        # Whole-tree markers match every file.
        (".", "pkg/module.py", True),
        ("", "pkg/module.py", True),
        ("./", "module.py", True),
        # A subtree path matches the directory and everything under it, mirroring
        # forward ``root / transform.path`` (a whole-subtree format), but nothing
        # outside it -- and not a sibling sharing the name as a prefix.
        ("pkg", "pkg", True),
        ("pkg", "pkg/module.py", True),
        ("pkg", "pkg/sub/deep.py", True),
        ("pkg/", "pkg/module.py", True),
        ("pkg", "other/module.py", False),
        ("pkg", "pkgother/module.py", False),
        # A single-file target matches exactly that file.
        ("pkg/module.py", "pkg/module.py", True),
        ("pkg/module.py", "pkg/other.py", False),
        # Ruff's directory walk keeps only Python sources, so a subtree never
        # formats data, prose, or golden text forward.
        (".", "pkg/stub.pyi", True),
        (".", "notebook.ipynb", True),
        (".", "pkg/results/local_cpu.json", False),
        (".", "README.md", False),
        ("pkg", "pkg/testdata/golden.txt", False),
        # Forward passes a single-file target to ruff verbatim, whatever its type.
        ("pkg/result.json", "pkg/result.json", True),
    ],
)
def test_ruff_format_matches_treats_path_as_subtree(
    ruff_path: str,
    public_path: str,
    expected: bool,
) -> None:
    """``ruff_format`` path matching mirrors the forward whole-subtree format.

    Forward ``_ruff_format`` formats ``root / transform.path`` as a subtree, so a
    subdir path (``pkg``) must match every Python source under it on import -- not
    only the literal path string. A literal-glob match would silently skip the
    post-import reformat for every file under a non-``"."`` target, and matching a
    non-Python file would reformat what the forward walk never touches.
    """
    transform = Transform(
        id="fmt",
        type="ruff_format",
        path=ruff_path,
        required=False,
        reversible=True,
    )
    assert _format_matches(transform, public_path) is expected


@pytest.mark.parametrize(
    ("path", "public_path", "expected"),
    [
        (".", "web/src/app.ts", True),
        (".", "web/src/App.tsx", True),
        (".", "web/styles.css", True),
        (".", "scripts/build.mjs", True),
        ("web", "web/src/app.ts", True),
        ("web", "other/app.ts", False),
        (".", "pkg/module.py", False),
        (".", "web/package.json", False),
        ("web/data.json", "web/data.json", True),
    ],
)
def test_biome_format_matches_the_sources_the_biome_hook_formats(
    path: str,
    public_path: str,
    expected: bool,
) -> None:
    transform = Transform(id="fmt", type="biome_format", path=path)
    assert _format_matches(transform, public_path) is expected


def test_import_rejects_empty_after_reverse_replace(tmp_path: Path):
    paths = _fixture(tmp_path, with_transform=False)
    config = tmp_path / "copy-empty-after.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]
        exclude = ["private.txt"]

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "from internal.demo"
        after = ""
        """,
        encoding="utf-8",
    )
    public_base = _copy_tree(paths.public_base, tmp_path / "public-base-empty-after")
    (public_base / "pkg/module.py").write_text(
        " import api\nVALUE = 'base'\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        " import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )

    with pytest.raises(ImportRequestError, match="empty replacement"):
        import_change_request(
            ImportRequest(
                config=load_config(config),
                public_base=public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=_copy_tree(paths.source_base, tmp_path / "destination"),
            ),
        )


def test_import_allows_relative_symlink_staying_inside(tmp_path: Path):
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/readme").symlink_to("../README.md")
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
        ),
    )

    assert [(change.public, change.action) for change in result.changes] == [
        ("pkg/readme", "created"),
    ]
    assert (destination / "internal/demo/pkg/readme").is_symlink()


def test_import_rejects_relative_symlink_escaping_public_tree(tmp_path: Path):
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/readme").symlink_to("../../escape")

    with pytest.raises(ImportRequestError, match="Symlink target escapes"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=_copy_tree(paths.source_base, tmp_path / "destination"),
            ),
        )


def test_import_rejects_excluded_public_path(tmp_path: Path):
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "private.txt").write_text("secret\n", encoding="utf-8")

    with pytest.raises(ImportRequestError, match="excluded or unmapped"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=_copy_tree(paths.source_base, tmp_path / "destination"),
            ),
        )


def test_import_reinserts_stripped_block_from_source(tmp_path: Path):
    """A public edit to a strip_block file imports by re-inserting the source block.

    Verbatim, rather than failing the whole import.

        strip_block is not invertible (the block is absent from the public tree),
        so the importer splices the source's block back at its original position and
        applies the public edit around it. Re-exporting strips the block again, so
        the destination still reproduces the public head; the import PR's CI is the
        human-review gate for any semantic conflict.
    """
    paths = _fixture(tmp_path, include_strip_block=True)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "README.md").write_text("public edit\n", encoding="utf-8")
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
        ),
    )

    # The imported README carries the public edit AND the source-only block.
    imported = (destination / "internal/demo/README.md").read_text(encoding="utf-8")
    assert imported == (
        "public edit\n<!-- internal:start -->\nprivate\n<!-- internal:end -->\n"
    )


def test_import_reinserts_a_block_and_its_line_strip_sharing_a_marker(tmp_path: Path):
    """A line strip whose marker prefixes a block strip's never re-inserts the block.

    ``.pre-commit-config.yaml`` strips ``# copybarista:internal:start`` blocks,
    then every remaining line carrying ``# copybarista:internal``. Reversal reads
    each strip's regions from the source; read from the RAW source, the line
    strip also owns the block's own marker lines, so it put a ``:start`` line
    back inside the block it opens and the next re-export raised "found nested
    start marker".
    """
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "strip_block"
        path = "c.yaml"
        start = "# copybarista:internal:start"
        end = "# copybarista:internal:end"
        required = false

        [[transform]]
        type = "internal_lines"
        path = "c.yaml"
        start = "# copybarista:internal"
        required = false
        """,
        encoding="utf-8",
    )
    source = (
        "hooks:\n"
        "  - id: a\n"
        "    # copybarista:internal:start\n"
        "    args: [--private]\n"
        "    # copybarista:internal:end\n"
        "  - id: b\n"
        "    files: x  # copybarista:internal\n"
    )
    loaded = load_config(config)
    exported = source
    for transform in loaded.transforms:
        exported = strip_source_text(exported, transform)
    source_base = tmp_path / "source-base"
    (source_base / "internal/demo").mkdir(parents=True)
    (source_base / "internal/demo/c.yaml").write_text(source, encoding="utf-8")
    public_base = tmp_path / "public-base"
    public_base.mkdir()
    (public_base / "c.yaml").write_text(exported, encoding="utf-8")
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "c.yaml").write_text(f"{exported}# public edit\n", encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=loaded,
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            verify=False,
        ),
    )

    imported = (destination / "internal/demo/c.yaml").read_text(encoding="utf-8")
    assert imported == f"{source}# public edit\n"


@pytest.mark.parametrize("reversible", ["true", "false"])
def test_import_reinserts_regions_after_an_earlier_replace(
    tmp_path: Path,
    reversible: str,
):
    """A strip's regions sit where export removed them, after every earlier rule.

    Every package's ``.pre-commit-config.yaml`` runs its ``loop.*`` replaces
    before its strips. Rebuilding each strip's input from strips alone shifted
    every offset by the replaces' length change, so a public edit landed on
    another line and the line it edited was deleted.
    """
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        f"""
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "c.yaml"
        before = "loop.pkg"
        after = "tools.pkg"
        required = false
        reversible = {reversible}

        [[transform]]
        type = "strip_block"
        path = "c.yaml"
        start = "# copybarista:internal:start"
        end = "# copybarista:internal:end"
        required = false

        [[transform]]
        type = "internal_lines"
        path = "c.yaml"
        start = "# copybarista:internal"
        required = false
        """,
        encoding="utf-8",
    )
    source = (
        "a: python -m loop.pkg one\n"
        "# copybarista:internal:start\n"
        "b: python -m loop.pkg two\n"
        "# copybarista:internal:end\n"
        "c: python -m loop.pkg three\n"
        "d: x  # copybarista:internal\n"
        "e: 1\n"
    )
    source_base = tmp_path / "source-base"
    (source_base / "internal/demo").mkdir(parents=True)
    (source_base / "internal/demo/c.yaml").write_text(source, encoding="utf-8")
    loaded = load_config(config)
    public_base = tmp_path / "public-base"
    export_folder(
        config=loaded,
        source_ref=source_base,
        destination=public_base,
        force=True,
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    edited = public_head / "c.yaml"
    edited.write_text(
        edited.read_text(encoding="utf-8").replace("e: 1", "e: 2"),
        encoding="utf-8",
    )
    destination = _copy_tree(source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=loaded,
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
        ),
    )

    imported = (destination / "internal/demo/c.yaml").read_text(encoding="utf-8")
    assert imported == source.replace("e: 1", "e: 2")


def _internal_lines_config(tmp_path: Path) -> Path:
    """Write a minimal config with one ``internal_lines`` transform."""
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "internal_lines"
        path = "pkg/*.py"
        start = "# copybarista:internal"
        required = false
        """,
        encoding="utf-8",
    )
    return config


def _run_internal_lines_import(
    *,
    tmp_path: Path,
    config: Path,
    source_module: str,
    public_head_module: str,
) -> Path:
    """Export the source, apply the public edit, import it back, return the dest file."""
    transform = load_config(config).transforms[0]
    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/m.py").write_text(source_module, encoding="utf-8")
    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    (public_base / "pkg/m.py").write_text(
        strip_source_text(source_module, transform),
        encoding="utf-8",
    )
    public_head = tmp_path / "public-head"
    (public_head / "pkg").mkdir(parents=True)
    (public_head / "pkg/m.py").write_text(public_head_module, encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")
    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )
    return destination / "internal/demo/pkg/m.py"


@pytest.mark.parametrize(
    ("source_module", "public_head_module"),
    [
        pytest.param(
            "def fn(name):\n"
            "    items = (\n"
            '        "ITEM_A",\n'
            '        "SECRET_B",  # copybarista:internal\n'
            "    )\n"
            "    return items\n",
            'def fn(name, *, extra):\n    items = ("ITEM_NEW", "ITEM_A")\n    return items\n',
            id="collapse-beside-a-surviving-neighbor",
        ),
        pytest.param(
            "def fallbacks(name):\n"
            "    items = (\n"
            '        "COMMON",\n'
            '        "SECRET",  # copybarista:internal\n'
            "    )\n"
            "    return items\n",
            "def fallbacks(name, *, allow):\n"
            '    picked = ("NEW", "COMMON")\n'
            "    return [p for p in picked if p in allow]\n",
            id="trailing-run-after-all-context-rewritten",
        ),
    ],
)
def test_merge_import_refuses_a_placement_that_breaks_python(
    tmp_path: Path,
    source_module: str,
    public_head_module: str,
):
    """A source-only line re-inserted into a rewritten tuple must not land.

    Source has a multi-line tuple with a ``# copybarista:internal`` entry; public
    collapses or rewrites the tuple, so the importer can place that entry only
    beside a surviving neighbor or at the end. The result re-strips to public,
    so the round-trip check passes -- but the orphaned ``"SECRET",`` line leaves
    the source unparsable, and an import PR auto-merges. The import refuses and
    rolls the destination back, leaving the entry for a person to place.
    """
    config = _internal_lines_config(tmp_path)

    with pytest.raises(
        ImportRequestError,
        match=r"^reversing pkg/m\.py broke its Python syntax at line \d+",
    ):
        _ = _run_internal_lines_import(
            tmp_path=tmp_path,
            config=config,
            source_module=source_module,
            public_head_module=public_head_module,
        )

    assert (tmp_path / "destination/internal/demo/pkg/m.py").read_text(
        encoding="utf-8",
    ) == source_module


def test_merge_import_never_jumps_run_backward_into_earlier_scope(tmp_path: Path):
    """A run whose preceding context was rewritten anchors FORWARD, never backward.

    The stripped run's own function body is rewritten in public (no line inside it
    aligns), but an UNRELATED earlier line (a module-level import) still aligns.
    Placement must NOT jump backward to that earlier line -- dropping the run at
    module top level, an entirely different scope, which the re-strip gate cannot
    catch (the marker line strips away wherever it lands). Instead it anchors to
    the nearest aligned line AT/AFTER the run, so the run lands at the tail of the
    rewritten span it belonged to (here within ``a``, before ``def b``).
    """
    config = _internal_lines_config(tmp_path)
    source_module = (
        "import os\n"
        "def a():\n"
        "    tmp = compute()\n"
        "    secret = 0  # copybarista:internal\n"
        "    return tmp\n"
        "def b():\n"
        "    return 2\n"
    )
    public_head_module = (
        "import os\ndef a(x):\n    return x * 2\ndef b():\n    return 2\n"
    )
    imported = _run_internal_lines_import(
        tmp_path=tmp_path,
        config=config,
        source_module=source_module,
        public_head_module=public_head_module,
    ).read_text(encoding="utf-8")

    lines = imported.splitlines()
    secret_line = next(i for i, s in enumerate(lines) if "secret = 0" in s)
    import_line = next(i for i, s in enumerate(lines) if s.startswith("import os"))
    def_a_line = next(i for i, s in enumerate(lines) if s.startswith("def a"))
    def_b_line = next(i for i, s in enumerate(lines) if s.startswith("def b"))
    # Must NOT sit at module top (right after 'import os', before def a).
    assert secret_line != import_line + 1
    # Lands within a's region: after def a, before def b.
    assert def_a_line < secret_line < def_b_line
    transform = load_config(config).transforms[0]
    assert strip_source_text(imported, transform) == public_head_module


def test_merge_import_appends_run_when_last_function_wholly_rewritten(tmp_path: Path):
    """A run in the last function, whose whole body was rewritten, appends at end.

    The run's preceding context is rewritten AND no kept line aligns after it, so
    it is trailing: append at the end. Re-export strips it again, reproducing the
    public head; placement is left for human review in the import PR.
    """
    config = _internal_lines_config(tmp_path)
    source_module = (
        "def a(name):\n"
        "    tmp = build()\n"
        "    secret = 0  # copybarista:internal\n"
        "    return tmp\n"
    )
    public_head_module = "def a(name, *, extra):\n    return [extra, 1, 2]\n"
    imported = _run_internal_lines_import(
        tmp_path=tmp_path,
        config=config,
        source_module=source_module,
        public_head_module=public_head_module,
    ).read_text(encoding="utf-8")

    assert "secret = 0  # copybarista:internal" in imported
    transform = load_config(config).transforms[0]
    assert strip_source_text(imported, transform) == public_head_module


def test_merge_import_leaves_unedited_lines_alone(tmp_path: Path):
    """An untouched line keeps its source bytes, whatever the reverse would do.

    A namespace-collapse rule is not injective backwards: once the internal
    prefix is gone, the public text cannot tell a module reference from a path
    segment, prose, or a URL. Reversing the whole file therefore rewrote lines
    the public side never edited -- measured on a real export, an XDG namespace
    segment gained a module prefix and broke the profile directory.

    Only the edited line carries an incoming change; every other line already has
    authoritative source bytes.
    """
    source_module = (
        "from loop.demo.core import run\n"
        'PROFILE = data_dir() / "vendor" / "demo" / "cache"\n'
        'URL = "https://pypi.org/project/demo/"\n'
        "VALUE = 1\n"
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "loop.demo${b}"
        after = "demo${b}"
        regex_groups = { b = "[^A-Za-z0-9_.]" }
        required = false
        """,
        encoding="utf-8",
    )
    exported = source_module.replace("loop.demo.core", "demo.core")
    public_head_module = exported.replace("VALUE = 1", "VALUE = 2")

    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/m.py").write_text(source_module, encoding="utf-8")
    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    (public_base / "pkg/m.py").write_text(exported, encoding="utf-8")
    public_head = tmp_path / "public-head"
    (public_head / "pkg").mkdir(parents=True)
    (public_head / "pkg/m.py").write_text(public_head_module, encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    imported = (destination / "internal/demo/pkg/m.py").read_text(encoding="utf-8")
    assert "VALUE = 2" in imported
    assert 'data_dir() / "vendor" / "demo" / "cache"' in imported
    assert 'URL = "https://pypi.org/project/demo/"' in imported
    assert "from loop.demo.core import run" in imported


def test_merge_import_preserves_unedited_lines_when_export_reorders(tmp_path: Path):
    """Restoration must survive an export that reorders lines.

    The export runs isort under the PUBLIC namespace, so imports can land in a
    different order than source. An earlier attempt aligned raw source against
    the export and matched only lines no rule rewrote, dropping every reordered
    or renamed line back onto the non-injective guess.
    """
    source_module = (
        "from loop.demo.zeta import z\n"
        "from loop.demo.alpha import a\n"
        'PROFILE = data_dir() / "vendor" / "demo" / "cache"\n'
        "VALUE = 1\n"
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "loop.demo${b}"
        after = "demo${b}"
        regex_groups = { b = "[^A-Za-z0-9_.]" }
        required = false
        """,
        encoding="utf-8",
    )
    exported = source_module.replace("loop.demo.", "demo.")
    public_head_module = exported.replace("VALUE = 1", "VALUE = 2")

    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/m.py").write_text(source_module, encoding="utf-8")
    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    (public_base / "pkg/m.py").write_text(exported, encoding="utf-8")
    public_head = tmp_path / "public-head"
    (public_head / "pkg").mkdir(parents=True)
    (public_head / "pkg/m.py").write_text(public_head_module, encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    imported = (destination / "internal/demo/pkg/m.py").read_text(encoding="utf-8")
    assert "VALUE = 2" in imported
    assert 'data_dir() / "vendor" / "demo" / "cache"' in imported
    assert "from loop.demo.zeta import z" in imported
    assert "from loop.demo.alpha import a" in imported


def test_successful_import_leaves_no_backup_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """The rollback snapshot must be removed when the import succeeds.

    Cleanup lived only inside the rollback path, so every successful import left
    a full copy of each touched file under a ``mkdtemp`` root -- source text
    accumulating in the system temp dir for the process's lifetime and beyond.
    """
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 2\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")
    # Private temp root: globbing the shared one counts a concurrent xdist
    # worker's backup as this import's.
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            verify=False,
        ),
    )

    assert not list(scratch.glob("copybarista-import-backup-*"))


def test_merge_import_keeps_source_only_lines_a_deletion_spans():
    """Deleting the lines around a stripped region must not delete the region.

    A public hunk is expressed in EXPORT lines, which do not include source-only
    ones, so replacing the hunk's whole source span consumed any stripped region
    inside it -- measured at 30 of 600 randomised splices. Asserted on the
    splice itself: the importer's later gates reject a lossy reversal, which
    hides the loss behind an error rather than showing it.
    """
    source_lines = ["a\n", "SRC_ONLY\n", "b\n", "c\n"]
    # The export drops the source-only line.
    ours_lines = ["a\n", "b\n", "c\n"]
    # The public edit deletes BOTH lines bracketing it.
    reversed_lines = ["c\n"]

    spliced = _splice_public_edits(
        reversed_ours_lines=ours_lines,
        reversed_lines=reversed_lines,
        source_lines=source_lines,
    )

    assert "SRC_ONLY\n" in spliced.splitlines(keepends=True)
    assert "a\n" not in spliced.splitlines(keepends=True)


@pytest.mark.parametrize(
    ("source", "ours", "edited", "expected"),
    [
        # A dropped source-only line between two aligned lines survives an edit
        # to its neighbour; a line at the boundary is not "dropped".
        ("a b SRC c", "a b c", "a B c", "a B SRC c"),
        ("SRC a b", "a b", "a B", "SRC a B"),
        ("a b SRC", "a b", "A b", "A b SRC"),
        # An edited line keeps the source-only line above it in place.
        ("a SRC b c", "a b c", "a B c", "a SRC B c"),
        # A pure insertion at the start, middle and end; an unaligned leading
        # source line is kept, not replaced by an insertion before it.
        ("a b", "a b", "X a b", "X a b"),
        ("a SRC b", "a b", "a X b", "a X SRC b"),
        ("a b", "a b", "a b X", "a b X"),
        ("s a", "a", "X a", "X s a"),
        # Nothing aligns at all: the edit replaces the whole source.
        ("s", "o", "N", "N"),
        # A mis-reversed edge line is replaced, not kept beside its edit. (Between
        # two aligned lines it is indistinguishable from a source-only line.)
        ("s a", "o a", "N a", "N a"),
        ("a s", "a o", "a N", "a N"),
        ("s a b", "o a b", "N a b", "N a b"),
        # Two independent hunks, each spliced at its own position.
        ("a b SRC c d", "a b c d", "A b c D", "A b SRC c D"),
        # A deletion spanning a dropped line keeps it.
        ("a SRC b c", "a b c", "c", "SRC c"),
        # An edit beside a reflowed line (W -> x1 x2) leaves its source lines alone.
        ("a b x1 x2 c", "a b x1x2 c", "a B x1x2 c", "a B x1 x2 c"),
        # An export line with no source lines at all is not a split reflow.
        ("a b", "a W1 W2 b", "a W1 NEW b", "a NEW b"),
        # An unaligned export line over an empty source gap is not a reflow gap.
        ("a b c", "a b W c", "a B X C", "a B X C"),
        # An edit that ends just before a gap holding loop-only lines leaves it.
        ("a b DROP c", "a b W c", "a B W c", "a B DROP c"),
        # An insertion at either edge of a reflowed line stays on its side of it.
        ("s a x1 x2", "a x1x2", "N a x1x2", "N s a x1 x2"),
        ("x1 x2 a", "x1x2 a", "x1x2 N a", "x1 x2 N a"),
    ],
)
def test_splice_public_edits_applies_each_hunk_at_its_source_position(
    source: str,
    ours: str,
    edited: str,
    expected: str,
) -> None:
    def lines(text: str) -> list[str]:
        return [f"{word}\n" for word in text.split()]

    spliced = _splice_public_edits(
        reversed_ours_lines=lines(ours),
        reversed_lines=lines(edited),
        source_lines=lines(source),
    )

    assert spliced == "".join(lines(expected))


@pytest.mark.parametrize(
    ("ours", "edited", "expected"),
    [
        # Deleting, replacing or inserting beside the reflowed line.
        ("a x1x2 b", "a b", "a b"),
        ("a x1x2 b", "a NEW b", "a NEW b"),
        ("a x1x2 b", "a NEW", "a NEW"),
        ("a x1x2 b", "a x1x2 NEW b", "a x1 x2 NEW b"),
        ("a x1x2 b", "a NEW x1x2 b", "a NEW x1 x2 b"),
        # Replacing the reflowed line together with an aligned neighbour.
        ("a x1x2 b", "A NEW b", "A NEW b"),
        ("a x1x2 b", "a NEW B", "a NEW B"),
    ],
)
def test_splice_public_edits_replaces_a_reflowed_line_with_its_edit(
    ours: str,
    edited: str,
    expected: str,
) -> None:
    """One export line that is two source lines is rewritten, not dropped.

    The formatter wraps ``x1x2`` into ``x1 x2`` in source; re-inserting those as
    dropped lines kept the old text beside the edit and broke the syntax.
    """

    def lines(text: str) -> list[str]:
        return [f"{word}\n" for word in text.split()]

    spliced = _splice_public_edits(
        reversed_ours_lines=lines(ours),
        reversed_lines=lines(edited),
        source_lines=lines("a x1 x2 b"),
    )

    assert spliced == "".join(lines(expected))


def test_splice_public_edits_keeps_dropped_lines_beside_a_reflowed_line():
    """A reflowed line's gap is replaced; a pure drop elsewhere still survives."""
    source_lines = ["a\n", "SRC\n", "b\n", "x1\n", "x2\n", "c\n"]

    spliced = _splice_public_edits(
        reversed_ours_lines=["a\n", "b\n", "x1x2\n", "c\n"],
        reversed_lines=["a\n", "B\n", "NEW\n", "c\n"],
        source_lines=source_lines,
    )

    assert spliced == "a\nSRC\nB\nNEW\nc\n"


@pytest.mark.parametrize(
    ("ours", "edited", "source"),
    [
        ("a x1x2 b", "a NEW b", "a DROP1 DROP2 x1 x2 b"),
        ("a x1x2 b", "a b", "a DROP1 DROP2 x1 x2 b"),
        ("a x1x2 b", "a NEW b", "a DROP b"),
    ],
)
def test_splice_public_edits_rejects_a_reflow_gap_holding_dropped_lines(
    ours: str,
    edited: str,
    source: str,
) -> None:
    """Replacing the reflowed line must not delete loop-only lines in its gap."""

    def lines(text: str) -> list[str]:
        return [f"{word}\n" for word in text.split()]

    with pytest.raises(
        ImportRequestError,
        match=(
            r"^Public edit replaces a reflowed line beside lines the export "
            r"dropped; cannot tell which source lines it owns$"
        ),
    ):
        _splice_public_edits(
            reversed_ours_lines=lines(ours),
            reversed_lines=lines(edited),
            source_lines=lines(source),
        )


def test_splice_public_edits_rejects_an_edit_inside_a_reflowed_run():
    """An edit to part of a rewritten run cannot say which source lines it owns."""
    with pytest.raises(ImportRequestError, match=r"^Public edit splits a line the"):
        _splice_public_edits(
            reversed_ours_lines=["a\n", "W1\n", "W2\n", "b\n"],
            reversed_lines=["a\n", "W1\n", "NEW\n", "b\n"],
            source_lines=["a\n", "x1\n", "x2\n", "x3\n", "b\n"],
        )
    with pytest.raises(ImportRequestError, match=r"^Public edit splits a line the"):
        _splice_public_edits(
            reversed_ours_lines=["W1\n", "W2\n", "b\n"],
            reversed_lines=["W1\n", "NEW\n", "b\n"],
            source_lines=["x1\n", "x2\n", "x3\n", "b\n"],
        )


def test_splice_public_edits_keeps_a_one_line_hunk_in_a_file_of_blank_lines():
    """``autojunk`` treats a line in over 1% of a 200+ line file as junk.

    A blank line qualifies in nearly every real file, so the one-line edit's hunk
    absorbed all 100 blank lines after it, and the source-only line among them
    moved to the end of the hunk.
    """
    ours = ["\n"] * 150 + ["A\n"] + ["\n"] * 100
    edited = ["\n"] * 150 + ["B\n"] + ["\n"] * 100
    source = ["\n"] * 150 + ["A\n"] + ["\n"] * 50 + ["SRC\n"] + ["\n"] * 50

    spliced = _splice_public_edits(
        reversed_ours_lines=ours,
        reversed_lines=edited,
        source_lines=source,
    )

    assert spliced == "".join(["\n"] * 150 + ["B\n"] + source[151:])


@pytest.mark.parametrize(
    ("public", "expected"),
    [
        # Each block's exported form is swapped back, once, in order.
        (
            "a\npub1\nb\npub2\nc\n",
            (
                "a\n# IF\nint1\n# ELSE\n# pub1\n# ENDIF\nb\n"
                "# IF\nint2\n# ELSE\n# pub2\n# ENDIF\nc\n"
            ),
        ),
        # Only the first occurrence is a block; a later identical line stays.
        (
            "a\npub1\nb\npub2\nc\npub1\n",
            (
                "a\n# IF\nint1\n# ELSE\n# pub1\n# ENDIF\nb\n"
                "# IF\nint2\n# ELSE\n# pub2\n# ENDIF\nc\npub1\n"
            ),
        ),
        # A rewritten public branch keeps its source-only sibling and markers.
        (
            "a\nPUB1\nb\npub2\nc\n",
            (
                "a\n# IF\nint1\n# ELSE\n# PUB1\n# ENDIF\nb\n"
                "# IF\nint2\n# ELSE\n# pub2\n# ENDIF\nc\n"
            ),
        ),
    ],
)
def test_reverse_else_blocks_restores_each_block_once(
    public: str,
    expected: str,
) -> None:
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    source = (
        "a\n# IF\nint1\n# ELSE\n# pub1\n# ENDIF\nb\n"
        "# IF\nint2\n# ELSE\n# pub2\n# ENDIF\nc\n"
    )

    assert (
        _reverse_else_blocks(
            source_text=source,
            public_text=public,
            transform=transform,
        )
        == expected
    )


def test_reverse_else_blocks_skips_a_block_with_an_empty_else_branch() -> None:
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    source = "a\n# IF\nint\n# ELSE\n# ENDIF\nb\n"

    assert (
        _reverse_else_blocks(
            source_text=source,
            public_text="a\nb\n",
            transform=transform,
        )
        == "a\nb\n"
    )


def test_reverse_else_blocks_advances_past_identical_internal_lines() -> None:
    """A later block cannot be restored inside an earlier internal branch."""
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    block = "# IF\npub\n# ELSE\n# pub\n# ENDIF\n"
    source = f"{block}between\n{block}"

    assert (
        _reverse_else_blocks(
            source_text=source,
            public_text="pub\nbetween\npub\n",
            transform=transform,
        )
        == source
    )


def test_reverse_else_blocks_continues_after_an_empty_else_branch() -> None:
    """An empty block cannot prevent restoration of a later populated block."""
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    empty = "# IF\ninternal1\n# ELSE\n# ENDIF\n"
    populated = "# IF\ninternal2\n# ELSE\n# public\n# ENDIF\n"

    assert (
        _reverse_else_blocks(
            source_text=f"{empty}between\n{populated}",
            public_text="between\npublic\n",
            transform=transform,
        )
        == f"between\n{populated}"
    )


@pytest.mark.parametrize("transform_type", ["uncomment", "strip_block"])
def test_reverse_transform_keeps_duplicate_edit_in_original_block(
    tmp_path: Path,
    *,
    transform_type: str,
) -> None:
    """An edited duplicate stays at the marked block's original position.

    Both reversals used the first equal emitted line in the whole document.
    When an identical line preceded the marked block, they wrapped that first
    line and left the public edit outside the markers. The source then encoded
    a different edit location even when a re-export happened to match.
    """
    if transform_type == "uncomment":
        transform = Transform(
            id="external",
            type="uncomment",
            path="pkg/*.py",
            start="# EXTERNAL START",
            end="# EXTERNAL END",
        )
        source = (
            "PUBLIC_ONLY = 1\n# EXTERNAL START\n# PUBLIC_ONLY = 1\n# EXTERNAL END\n"
        )
        exported, _count = uncomment_source_text(source, transform)
        source_base = tmp_path / "source-base"
        (source_base / "internal/demo/pkg").mkdir(parents=True)
        (source_base / "internal/demo/pkg/m.py").write_text(source, encoding="utf-8")
        paths = _fixture(tmp_path / "fixture")
        importer = ChangeRequestImporter(
            config=load_config(paths.config),
            public_base=tmp_path / "public-base",
            public_head=tmp_path / "public-head",
            source_base=source_base,
            destination=tmp_path / "destination",
            verify=False,
        )
        reverse = importer._recomment_source_blocks(
            public_path="pkg/m.py",
            source_path="internal/demo/pkg/m.py",
            transform=transform,
            content=exported.replace(
                "PUBLIC_ONLY = 1\nPUBLIC_ONLY = 1\n",
                "PUBLIC_ONLY = 1\nPUBLIC_ONLY = 2\n",
            ).encode(),
        ).decode()
        reexported = uncomment_source_text(reverse, transform)[0]
        expected = source.replace("# PUBLIC_ONLY = 1", "# PUBLIC_ONLY = 2")
    else:
        transform = Transform(
            id="internal",
            type="strip_block",
            path="pkg/*.py",
            start="# IF INTERNAL",
            else_marker="# ELSE",
            end="# ENDIF",
        )
        source = (
            "PUBLIC_ONLY = 1\n"
            "# IF INTERNAL\n"
            "INTERNAL_ONLY = 1\n"
            "# ELSE\n"
            "# PUBLIC_ONLY = 1\n"
            "# ENDIF\n"
        )
        exported = strip_source_text(source, transform)
        edited = exported.replace(
            "PUBLIC_ONLY = 1\nPUBLIC_ONLY = 1\n",
            "PUBLIC_ONLY = 1\nPUBLIC_ONLY = 2\n",
        )
        reverse = _reverse_else_blocks(
            source_text=source,
            public_text=edited,
            transform=transform,
        )
        reexported = strip_source_text(reverse, transform)
        expected = source.replace("# PUBLIC_ONLY = 1", "# PUBLIC_ONLY = 2")

    assert reverse == expected
    assert reexported == "PUBLIC_ONLY = 1\nPUBLIC_ONLY = 2\n"


def test_reverse_else_blocks_edits_later_identical_internal_text() -> None:
    """An edited later branch cannot replace matching earlier internal text."""
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    first = "# IF\nEDITED\n# ELSE\n# public1\n# ENDIF\n"
    second = "# IF\ninternal2\n# ELSE\n# public2\n# ENDIF\n"

    assert (
        _reverse_else_blocks(
            source_text=f"{first}between\n{second}",
            public_text="public1\nbetween\nEDITED\n",
            transform=transform,
        )
        == f"{first}between\n# IF\ninternal2\n# ELSE\n# EDITED\n# ENDIF\n"
    )


def test_reverse_else_blocks_edits_second_identical_branch_by_position() -> None:
    """An edited repeated branch retains the second block's source sibling."""
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    first = "# IF\ninternal1\n# ELSE\n# public\n# ENDIF\n"
    second = "# IF\ninternal2\n# ELSE\n# public\n# ENDIF\n"

    assert (
        _reverse_else_blocks(
            source_text=f"{first}between\n{second}",
            public_text="public\nbetween\nEDITED\n",
            transform=transform,
        )
        == f"{first}between\n# IF\ninternal2\n# ELSE\n# EDITED\n# ENDIF\n"
    )


def test_reverse_else_blocks_keeps_adjacent_public_edit_outside_markers() -> None:
    """An adjacent public edit cannot be absorbed into the transformed block.

    The header and else body form one diff replacement when both change. Bounds
    inferred only from surviving context wrap the header into the else branch,
    silently removing its executable assignment while re-export still matches.
    """
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    source = "HEADER = 0\n# IF\nINTERNAL = 1\n# ELSE\n# PUBLIC = 1\n# ENDIF\nTAIL = 1\n"

    reversed_text = _reverse_else_blocks(
        source_text=source,
        public_text="HEADER = 1\nPUBLIC = 2\nTAIL = 1\n",
        transform=transform,
    )

    assert reversed_text == source.replace("HEADER = 0", "HEADER = 1").replace(
        "# PUBLIC = 1",
        "# PUBLIC = 2",
    )
    assert strip_source_text(reversed_text, transform) == (
        "HEADER = 1\nPUBLIC = 2\nTAIL = 1\n"
    )


def test_reverse_uncomment_keeps_adjacent_public_edit_outside_markers(
    tmp_path: Path,
) -> None:
    """An adjacent public edit stays outside an uncomment block's markers."""
    transform = Transform(
        id="x",
        type="uncomment",
        path="pkg/*.py",
        start="# EXTERNAL START",
        end="# EXTERNAL END",
    )
    source = "HEADER = 0\n# EXTERNAL START\n# PUBLIC = 1\n# EXTERNAL END\nTAIL = 1\n"
    paths = _fixture(tmp_path)
    source_path = paths.source_base / "internal/demo/pkg/module.py"
    source_path.write_text(source, encoding="utf-8")
    importer = ChangeRequestImporter(
        config=load_config(paths.config),
        public_base=paths.public_base,
        public_head=tmp_path / "public-head",
        source_base=paths.source_base,
        destination=tmp_path / "destination",
        verify=False,
    )

    reversed_text = importer._recomment_source_blocks(
        public_path="pkg/module.py",
        source_path="internal/demo/pkg/module.py",
        transform=transform,
        content=b"HEADER = 1\nPUBLIC = 2\nTAIL = 1\n",
    ).decode()

    assert reversed_text == source.replace("HEADER = 0", "HEADER = 1").replace(
        "# PUBLIC = 1",
        "# PUBLIC = 2",
    )
    assert uncomment_source_text(reversed_text, transform)[0] == (
        "HEADER = 1\nPUBLIC = 2\nTAIL = 1\n"
    )


def test_reverse_uncomment_rejects_variable_adjacent_edit_bounds(
    tmp_path: Path,
) -> None:
    """A resized uncomment block plus adjacent edit has no safe boundary."""
    transform = Transform(
        id="x",
        type="uncomment",
        path="pkg/*.py",
        start="# EXTERNAL START",
        end="# EXTERNAL END",
    )
    source = "HEADER = 0\n# EXTERNAL START\n# PUBLIC = 1\n# EXTERNAL END\nTAIL = 1\n"
    paths = _fixture(tmp_path)
    source_path = paths.source_base / "internal/demo/pkg/module.py"
    source_path.write_text(source, encoding="utf-8")
    importer = ChangeRequestImporter(
        config=load_config(paths.config),
        public_base=paths.public_base,
        public_head=tmp_path / "public-head",
        source_base=paths.source_base,
        destination=tmp_path / "destination",
        verify=False,
    )

    with pytest.raises(ImportRequestError, match="positional boundary"):
        importer._recomment_source_blocks(
            public_path="pkg/module.py",
            source_path="internal/demo/pkg/module.py",
            transform=transform,
            content=b"HEADER = 1\nPUBLIC = 2\nEXTRA = 2\nTAIL = 1\n",
        )


def test_reverse_else_blocks_keeps_each_edited_public_line() -> None:
    """A multiline public branch retains every edited line independently."""
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    source = "# IF\nINTERNAL = 1\n# ELSE\n# FIRST = 1\n# SECOND = 1\n# ENDIF\n"

    reversed_text = _reverse_else_blocks(
        source_text=source,
        public_text="FIRST = 2\nSECOND = 2\n",
        transform=transform,
    )

    assert reversed_text == source.replace("# FIRST = 1", "# FIRST = 2").replace(
        "# SECOND = 1",
        "# SECOND = 2",
    )
    assert strip_source_text(reversed_text, transform) == "FIRST = 2\nSECOND = 2\n"


def test_reverse_else_blocks_preserves_unedited_comment_bytes() -> None:
    """An unchanged branch restores the source's exact comment spelling."""
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    source = "# IF\nINTERNAL = 1\n# ELSE\n#PUBLIC = 1\n# ENDIF\n"
    exported = strip_source_text(source, transform)

    assert (
        _reverse_else_blocks(
            source_text=source,
            public_text=exported,
            transform=transform,
        )
        == source
    )


@pytest.mark.parametrize(
    ("source_public_lines", "edited_public_lines"),
    [
        ("# PUBLIC = 1\n", "PUBLIC = 2\nEXTRA = 2\n"),
        ("# PUBLIC = 1\n# EXTRA = 1\n", "PUBLIC = 2\n"),
    ],
)
def test_reverse_else_blocks_rejects_variable_adjacent_edit_bounds(
    source_public_lines: str,
    edited_public_lines: str,
) -> None:
    """A resized block plus adjacent edit has no safe positional boundary."""
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    source = (
        "HEADER = 0\n"
        "# IF\n"
        "INTERNAL = 1\n"
        "# ELSE\n"
        f"{source_public_lines}"
        "# ENDIF\n"
        "TAIL = 1\n"
    )

    with pytest.raises(ImportRequestError, match="positional boundary"):
        _reverse_else_blocks(
            source_text=source,
            public_text=f"HEADER = 1\n{edited_public_lines}TAIL = 1\n",
            transform=transform,
        )


def test_reverse_else_blocks_rejects_resized_adjacent_blocks() -> None:
    """Two adjacent rewritten blocks cannot divide a resized replacement hunk."""
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    first = "# IF\nINTERNAL1 = 1\n# ELSE\n# PUBLIC1 = 1\n# ENDIF\n"
    second = "# IF\nINTERNAL2 = 1\n# ELSE\n# PUBLIC2 = 1\n# ENDIF\n"

    with pytest.raises(ImportRequestError, match="positional boundary"):
        _reverse_else_blocks(
            source_text=f"{first}{second}",
            public_text="PUBLIC1 = 2\nEXTRA = 2\nPUBLIC2 = 2\n",
            transform=transform,
        )


def test_reverse_replace_honors_regex_groups_and_module_mode() -> None:
    """Reverse replacement uses each configured matching discipline."""
    regex = Transform(
        id="regex",
        type="replace",
        path="m",
        before="internal.${s}",
        after="public.${s}",
        regex_groups=(("s", "[A-Za-z_]"),),
    )
    module = Transform(
        id="module",
        type="replace",
        path="m",
        before="internal.lib.userdirs",
        after="public.lib.userdirs",
        module=True,
    )

    assert (
        _reverse_replace(transform=regex, text="public.x public.1")
        == "internal.x public.1"
    )
    assert _reverse_replace(
        transform=module,
        text="from public.lib import userdirs\npublic.lib.userdirs.data_dir()\n",
    ) == ("from internal.lib import userdirs\ninternal.lib.userdirs.data_dir()\n")


@pytest.mark.parametrize(
    ("edited_body", "expected"),
    [
        ('    "RenamedCLI",\n', '    # "RenamedCLI",  # copybarista:external\n'),
        (
            '    "FirstCLI",\n    "SecondCLI",\n',
            (
                '    # "FirstCLI",  # copybarista:external\n'
                '    # "SecondCLI",  # copybarista:external\n'
            ),
        ),
    ],
)
def test_recomment_block_rebuilds_an_inline_marker(
    edited_body: str,
    expected: str,
) -> None:
    """An inline marker carries body and marker on ONE line; rebuild it.

    Treating it as a block prepended the pre-edit source line and appended the
    edit beneath it, so the public change was discarded and the old value
    re-exported.
    """
    transform = Transform(
        id="u",
        type="uncomment",
        path="pkg/*.py",
        start="# copybarista:external",
    )

    out = _recomment_block(
        edited_body,
        '    # "PublicCLI",  # copybarista:external\n',
        transform,
    )

    assert "PublicCLI" not in out
    assert out == expected
    assert uncomment_source_text(out, transform)[0] == edited_body


def test_recomment_keeps_markers_when_another_line_also_changed(tmp_path: Path):
    """An edit elsewhere in the file must not disable block reconstruction.

    Reconstruction required the surrounding public text to be byte-identical, so
    any unrelated edit -- or an earlier block already restored -- wrote the
    uncommented body to source. Re-export still reproduced the public head, so
    no downstream gate caught the lost markers.
    """
    source_module = (
        "HEADER = 1\n"
        "# copybarista:external:start\n"
        "# PUBLIC_ONLY = 1\n"
        "# copybarista:external:end\n"
        "TAIL = 9\n"
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "uncomment"
        path = "pkg/*.py"
        start = "# copybarista:external:start"
        end = "# copybarista:external:end"
        required = false
        """,
        encoding="utf-8",
    )
    loaded = load_config(config)
    transform = loaded.transforms[0]
    exported, _count = uncomment_source_text(source_module, transform)
    edited = exported.replace("PUBLIC_ONLY = 1", "PUBLIC_ONLY = 2").replace(
        "HEADER = 1",
        "HEADER = 7",
    )

    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/m.py").write_text(source_module, encoding="utf-8")
    importer = ChangeRequestImporter(
        config=loaded,
        public_base=tmp_path / "pb",
        public_head=tmp_path / "ph",
        source_base=source_base,
        destination=tmp_path / "dest",
        verify=False,
        merge_import=True,
    )

    reversed_text = importer._recomment_source_blocks(
        public_path="pkg/m.py",
        source_path="internal/demo/pkg/m.py",
        transform=transform,
        content=edited.encode(),
    ).decode()

    assert "# copybarista:external:start" in reversed_text
    assert "# PUBLIC_ONLY = 2" in reversed_text
    assert uncomment_source_text(reversed_text, transform)[0] == edited


def test_uncomment_reverse_anchors_block_to_its_own_line(tmp_path: Path):
    """The exported body must be matched as whole lines, never as a substring.

    A bare ``str.replace`` hit the body inside an earlier line that merely ended
    with the same text, splicing the markers mid-identifier into a tree that no
    longer exports. Asserted on the reversal itself: ``_splice_public_edits``
    rebuilds from source and would mask the corruption end-to-end.
    """
    source_module = (
        "OTHER_VALUE = 1\n"
        "# copybarista:external:start\n"
        "# VALUE = 1\n"
        "# copybarista:external:end\n"
        "TAIL = 9\n"
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "uncomment"
        path = "pkg/*.py"
        start = "# copybarista:external:start"
        end = "# copybarista:external:end"
        required = false
        """,
        encoding="utf-8",
    )
    loaded = load_config(config)
    transform = loaded.transforms[0]
    exported, _count = uncomment_source_text(source_module, transform)

    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/m.py").write_text(source_module, encoding="utf-8")

    importer = ChangeRequestImporter(
        config=loaded,
        public_base=tmp_path / "public-base",
        public_head=tmp_path / "public-head",
        source_base=source_base,
        destination=tmp_path / "destination",
        verify=False,
        merge_import=True,
    )
    reversed_bytes = importer._recomment_source_blocks(
        public_path="pkg/m.py",
        source_path="internal/demo/pkg/m.py",
        transform=transform,
        content=exported.encode(),
    )

    assert reversed_bytes.decode() == source_module


def test_merge_import_recomments_edited_uncomment_block(tmp_path: Path):
    """An edit INSIDE an uncomment block keeps the markers and comment prefix.

    Restoration matched the exported body verbatim, so any edit to it fell
    through and wrote the uncommented text to source. Re-export reproduced the
    public head from that, so no downstream gate caught the lost markers.
    """
    source_module = (
        'VALUE = "hello"\n'
        "# copybarista:external:start\n"
        "# PUBLIC_ONLY = 1\n"
        "# copybarista:external:end\n"
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "uncomment"
        path = "pkg/*.py"
        start = "# copybarista:external:start"
        end = "# copybarista:external:end"
        required = false
        """,
        encoding="utf-8",
    )
    transform = load_config(config).transforms[0]
    exported, _count = uncomment_source_text(source_module, transform)
    public_head_module = exported.replace("PUBLIC_ONLY = 1", "PUBLIC_ONLY = 2")

    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/m.py").write_text(source_module, encoding="utf-8")
    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    (public_base / "pkg/m.py").write_text(exported, encoding="utf-8")
    public_head = tmp_path / "public-head"
    (public_head / "pkg").mkdir(parents=True)
    (public_head / "pkg/m.py").write_text(public_head_module, encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    imported = (destination / "internal/demo/pkg/m.py").read_text(encoding="utf-8")
    assert imported == source_module.replace("PUBLIC_ONLY = 1", "PUBLIC_ONLY = 2")
    assert uncomment_source_text(imported, transform)[0] == public_head_module


def test_merge_import_restores_uncomment_block(tmp_path: Path):
    """An ``uncomment`` block must reverse back to its commented source form.

    Export replaces the block with its uncommented body, so public holds a
    transformed form rather than a subset. Reaching the ``replace`` bucket, its
    empty ``before``/``after`` reversed as a no-op and the markers were written
    away permanently -- re-export then reproduced public, so nothing downstream
    noticed.
    """
    source_module = (
        'VALUE = "hello"\n'
        "# copybarista:external:start\n"
        "# PUBLIC_ONLY = 1\n"
        "# copybarista:external:end\n"
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "uncomment"
        path = "pkg/*.py"
        start = "# copybarista:external:start"
        end = "# copybarista:external:end"
        required = false
        """,
        encoding="utf-8",
    )
    transform = load_config(config).transforms[0]
    exported, _count = uncomment_source_text(source_module, transform)
    public_head_module = exported.replace('"hello"', '"hello world"')

    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/m.py").write_text(source_module, encoding="utf-8")
    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    (public_base / "pkg/m.py").write_text(exported, encoding="utf-8")
    public_head = tmp_path / "public-head"
    (public_head / "pkg").mkdir(parents=True)
    (public_head / "pkg/m.py").write_text(public_head_module, encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    imported = (destination / "internal/demo/pkg/m.py").read_text(encoding="utf-8")
    assert imported == source_module.replace('"hello"', '"hello world"')
    assert uncomment_source_text(imported, transform)[0] == public_head_module


def test_merge_import_reverses_else_block_with_public_edit_below(tmp_path: Path):
    """An ``if internal/else/endif`` block reverses even with a public edit nearby.

    An else-branch ``strip_block`` does not delete a region: on export it replaces
    the whole block with its else branch, uncommented. The importer must reverse it
    by restoring the full source block (internal branch + markers) around the
    public edit, not refuse. Regression: else-branch strips raised "cannot be
    reversed by re-insertion", wedging any import of a file that carries one.
    Re-export replays the same substitution, reproducing the public head.
    """
    source_module = (
        "HEADER = 0\n"
        "# copybarista:if internal\n"
        '_DEFAULT = "INTERNAL_VALUE"\n'
        "# copybarista:else\n"
        '# _DEFAULT = "PUBLIC_VALUE"\n'
        "# copybarista:endif\n"
        "def f():\n"
        "    return 1\n"
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "strip_block"
        path = "pkg/*.py"
        start = "# copybarista:if internal"
        else = "# copybarista:else"
        end = "# copybarista:endif"
        required = false
        """,
        encoding="utf-8",
    )
    transform = load_config(config).transforms[0]
    exported = strip_source_text(source_module, transform)
    # Public edit: change the function body BELOW the else block.
    public_head_module = exported.replace("return 1", "return 2")

    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/m.py").write_text(source_module, encoding="utf-8")
    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    (public_base / "pkg/m.py").write_text(exported, encoding="utf-8")
    public_head = tmp_path / "public-head"
    (public_head / "pkg").mkdir(parents=True)
    (public_head / "pkg/m.py").write_text(public_head_module, encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    imported = (destination / "internal/demo/pkg/m.py").read_text(encoding="utf-8")
    # The internal branch and its markers are restored around the public edit.
    assert "# copybarista:if internal" in imported
    assert '_DEFAULT = "INTERNAL_VALUE"' in imported
    assert "return 2" in imported
    # Re-export reproduces the public head.
    assert strip_source_text(imported, transform) == public_head_module


def test_merge_import_reconciles_public_rewrite_of_stripped_region_context(
    tmp_path: Path,
):
    """A public rewrite BELOW an ``internal_lines`` region merges, not refuses.

    A public edit rewrites lines beneath a stripped region, leaving the region's
    neighbor lines intact. The offset splice no longer re-strips back to the
    incoming public text (the size change above shifts the offset), so the old
    per-file gate refused with "does not reproduce". The importer must instead
    anchor the source-only line to its (unique, surviving) neighbor and re-insert
    it there. Re-export then strips the line again, reproducing public head.
    """
    source_module = (
        "HEADER = 1\n"
        "\n"
        "SECRET = 2  # copybarista:internal\n"
        "\n"
        "def public_fn(name):\n"
        '    return "old body"\n'
    )
    # The public author rewrites lines BELOW the stripped region (the function
    # body), leaving the marker line untouched. The insertion offset for the
    # source-only line is displaced by the size change above it, so the plain
    # offset splice no longer re-strips back to public -- but diff3 reconciles
    # cleanly because nothing overlaps the marker line itself.
    public_head_module = (
        "HEADER = 1\n"
        "\n"
        "\n"
        "def public_fn(name, *, extra):\n"
        '    result = "new body"\n'
        "    return result\n"
    )
    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/m.py").write_text(source_module, encoding="utf-8")
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "internal_lines"
        path = "pkg/*.py"
        start = "# copybarista:internal"
        required = false
        """,
        encoding="utf-8",
    )
    # Public base = the source's real export (internal line stripped).
    stripped = strip_source_text(source_module, load_config(config).transforms[0])
    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    (public_base / "pkg/m.py").write_text(stripped, encoding="utf-8")
    public_head = tmp_path / "public-head"
    (public_head / "pkg").mkdir(parents=True)
    (public_head / "pkg/m.py").write_text(public_head_module, encoding="utf-8")
    destination = _copy_tree(source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    imported = (destination / "internal/demo/pkg/m.py").read_text(encoding="utf-8")
    # The public rewrite landed AND the source-only internal line was preserved.
    assert "SECRET = 2  # copybarista:internal" in imported
    assert "extra" in imported
    assert "new body" in imported
    # Re-stripping the imported source reproduces the public head exactly.
    assert (
        strip_source_text(imported, load_config(config).transforms[0])
        == public_head_module
    )


@pytest.mark.parametrize(
    ("transform", "source", "edit_from", "edit_to"),
    [
        # Canonical block: start marker at line start, inclusive.
        (
            Transform(id="x", type="strip_block", path="m", start="# S", end="# E"),
            "keep a\n# S\nsecret\n# E\nkeep b\n",
            "keep a",
            "keep A",
        ),
        # internal_lines: one marker-carrying line per region.
        (
            Transform(id="x", type="internal_lines", path="m", start="# INT"),
            "import a\nimport secret  # INT\nVALUE = 1\n",
            "VALUE = 1",
            "VALUE = 2",
        ),
        # inclusive=False: export keeps the marker lines, removes only the
        # interior between them.
        (
            Transform(
                id="x",
                type="strip_block",
                path="m",
                start="# S",
                end="# E",
                inclusive=False,
            ),
            "keep a\n# S\nsecret\n# E\nkeep b\n",
            "keep b",
            "keep B",
        ),
        # Mid-line start marker: text before the block does not end in a newline,
        # so export does NOT collapse the trailing newline after the end marker.
        (
            Transform(id="x", type="strip_block", path="m", start="# S", end="# E"),
            "prefix # S\nsecret\n# E\nkeep\n",
            "keep",
            "kept",
        ),
        # Multiple blocks in one file.
        (
            Transform(id="x", type="strip_block", path="m", start="# S", end="# E"),
            "a\n# S\nx\n# E\nb\n# S\ny\n# E\nc\n",
            "b",
            "B",
        ),
        # Removed block content coincides with kept text: a byte-diff derivation
        # mis-attributes the region (matches kept ``code`` against the exported
        # form); a marker-anchored derivation stays exact. The edit is after the
        # last block so no region offset shifts.
        (
            Transform(id="x", type="strip_block", path="m", start="# S", end="# E"),
            "# S\n# E\nimport os\n# S\n# E\ncode\ncode\n# S\ndata\n# E\ntail\n",
            "tail",
            "TAIL",
        ),
        # Blank lines after an inclusive block are collapsed into the cut, so the
        # removed region must include them for an exact round-trip.
        (
            Transform(id="x", type="strip_block", path="m", start="# S", end="# E"),
            "a\n# S\nx\n# E\n\n\nb\n",
            "b",
            "B",
        ),
    ],
)
def test_splice_source_only_regions_reinserts_and_round_trips(
    transform: Transform,
    source: str,
    edit_from: str,
    edit_to: str,
):
    """Re-inserting a transform's source-only regions must round-trip.

    The contract: derive the public tree from the REAL export of the source
    (``strip_source_text``, the same code the export runs), apply a public edit,
    splice the source's removed regions back into it, and re-export that result.
    Re-export must reproduce the edited public text exactly. The export function
    is the ground-truth oracle, so ``_removed_regions`` must agree with it across
    every block shape (inclusive/exclusive markers, mid-line markers, multiple
    blocks) or the round-trip breaks. A hand-written approximation of the
    stripping (the earlier bug) drifts from the real export and corrupts.
    """
    exported = strip_source_text(source, transform)
    public = exported.replace(edit_from, edit_to)
    reversed_text = _splice_source_only_regions(
        source_text=source,
        public_text=public,
        transform=transform,
    )
    assert strip_source_text(reversed_text, transform) == public


_INTERNAL_LINES = Transform(id="il", type="internal_lines", path="m.py", start="# INT")


def test_anchor_preserves_source_order_of_multiple_runs():
    """Two source-only runs must keep their SOURCE order when placed together.

    When several runs collapse onto the same public anchor position (their local
    context was rewritten to a single line), inserting them must preserve their
    original file order. Regression: a bottom-up splice at one index prepended
    each later run, reversing them -- the two distinct removed regions came out
    swapped while re-strip still equalled public (the gate cannot see order).
    """
    source = (
        "aaa\n"
        "first_A = 0  # INT\n"
        "first_B = 0  # INT\n"
        "bbb\n"
        "second_A = 0  # INT\n"
        "second_B = 0  # INT\n"
        "tail\n"
    )
    public = "X\ntail\n"

    out = _anchor_source_only_regions(
        source_text=source,
        public_text=public,
        transform=_INTERNAL_LINES,
    )
    assert out is not None
    assert strip_source_text(out, _INTERNAL_LINES) == public
    # first_* run must appear before second_* run.
    assert out.index("first_A") < out.index("second_A")


def test_anchor_rejects_non_monotonic_public_reorder():
    """A public block REORDER (non-monotonic alignment) must not silently detach.

    When public reorders whole blocks so the run's neighbors move past each other,
    the run's surviving neighbors no longer bracket a single slot; placing it by
    one neighbor detaches it from the others. That is an undetermined position and
    must be rejected, not silently emitted at the wrong spot. Regression: the run
    landed at end-of-file, detached from its true neighbors.
    """
    source = "h1\nh2\nnote = 0  # INT\nt1\nt2\n"
    public = "t1\nt2\nh1\nh2\n"  # Blocks reordered.

    out = _anchor_source_only_regions(
        source_text=source,
        public_text=public,
        transform=_INTERNAL_LINES,
    )
    # The run's slot did not survive as a contiguous region -> reject.
    assert out is None


def test_anchor_places_trailing_run_after_rewritten_neighbor():
    """A run at EOF whose neighbor was rewritten appends after it, not reject.

    When a run is the last thing in the file and its only neighbor (the preceding
    line) was rewritten, tail placement is unambiguous: it goes after that
    rewritten line. Regression: this was falsely rejected because no kept line
    followed the run and the before-neighbor did not align.
    """
    source = "keep_top\nreal = 1\nnote = 0  # INT\n"
    public = "keep_top\nreal = 2\n"  # 'real' rewritten.

    out = _anchor_source_only_regions(
        source_text=source,
        public_text=public,
        transform=_INTERNAL_LINES,
    )
    assert out is not None
    assert strip_source_text(out, _INTERNAL_LINES) == public
    # The run lands after the rewritten 'real = 2' line (tail of its region).
    assert out.index("note") > out.index("real = 2")


@pytest.mark.parametrize(
    ("source", "public"),
    [
        # No blank line precedes the slot: the blank line was silently dropped.
        ("a\n# S\nx\n# E\n\nb\n", "top\na\nb\n"),
        # A blank line precedes the slot: the run was rejected as detached.
        ("a\n\nc\n# S\nx\n# E\n\nb\n", "top\na\n\nc\nb\n"),
    ],
)
def test_anchor_restores_blank_lines_an_inclusive_block_cut_took(
    source: str,
    public: str,
):
    """Anchoring must treat the blank lines an inclusive cut took as source-only.

    Export collapses the blank lines after an inclusive block into the cut, so
    they are absent from public. Counted as kept, each one aligned to nothing:
    the run before it was rejected whenever public held any earlier blank line,
    and otherwise re-inserted without it -- a source the re-strip gate accepts
    while the blank line is gone. The edit above the block shifts every offset,
    so placement goes through anchoring rather than the offset splice.
    """
    block = Transform(id="x", type="strip_block", path="m", start="# S", end="# E")

    out = _anchor_source_only_regions(
        source_text=source,
        public_text=public,
        transform=block,
    )

    assert out == f"top\n{source}"


def test_removed_regions_rejects_else_block_rewrite():
    """An ``else``-branch strip_block cannot be reversed by re-insertion.

    Export keeps the else branch and uncomments it, so the public tree holds a
    rewritten form absent from source. ``_removed_regions`` must refuse rather
    than fabricate a region that would corrupt the source on import.
    """
    transform = Transform(
        id="x",
        type="strip_block",
        path="m",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    source = "a\n# IF\ninternal\n# ELSE\n# public_line\n# ENDIF\nb\n"
    with pytest.raises(ImportRequestError, match="cannot be reversed"):
        _removed_regions(source_text=source, transform=transform)


def test_removed_regions_allows_else_transform_on_file_without_block():
    """An else-transform whose glob matches a file with no block is a no-op.

    The else-branch rejection must key on the source file actually containing
    the block, not merely matching the transform's glob. A file like
    ``ratelimit.py`` that carries no ``# IF`` marker was never rewritten, so
    importing an unrelated edit to it must succeed with zero re-inserted regions
    rather than being blocked as non-reversible.
    """
    transform = Transform(
        id="x",
        type="strip_block",
        path="**/*.py",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )
    source = "def limiter() -> None:\n    return None\n"
    assert _removed_regions(source_text=source, transform=transform) == []


def test_import_allows_strip_block_glob_match_without_block(tmp_path: Path):
    """A strip_block transform that finds no block in the source file is a no-op.

    Importing a public change to that file must succeed.

        Copybara treats a transform that changes nothing as a no-op rather than an
        error (see Replace.java: ``TransformationStatus.noop(... "was a no-op
        because it didn't ...")`` and the same in FilterReplace.java). Copybarista's
        importer previously rejected any path merely *matching* a strip_block glob,
        even when the file contained no block markers -- diverging from that
        behaviour. This guards the no-op case: the strip removed nothing, so the
        public content reverses unchanged.
    """
    paths = _fixture(tmp_path, include_strip_block_noop=True)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'edited'\n",
        encoding="utf-8",
    )

    import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=_copy_tree(paths.source_base, tmp_path / "destination"),
        ),
    )


def test_import_rejects_public_base_mismatch(tmp_path: Path):
    paths = _fixture(tmp_path)
    public_base = _copy_tree(paths.public_base, tmp_path / "bad-public-base")
    (public_base / "README.md").write_text("stale\n", encoding="utf-8")

    with pytest.raises(ImportRequestError, match="public base"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=public_base,
                public_head=paths.public_base,
                source_base=paths.source_base,
                destination=_copy_tree(paths.source_base, tmp_path / "destination"),
            ),
        )


def test_tree_snapshot_diff_reports_create_modify_delete(tmp_path: Path):
    base = tmp_path / "base"
    head = tmp_path / "head"
    base.mkdir()
    head.mkdir()
    (base / "delete.txt").write_text("delete\n", encoding="utf-8")
    (base / "modify.txt").write_text("old\n", encoding="utf-8")
    (head / "modify.txt").write_text("new\n", encoding="utf-8")
    (head / "create.txt").write_text("create\n", encoding="utf-8")

    diff = TreeSnapshot.from_root(base).diff(TreeSnapshot.from_root(head))

    assert [(change.path, change.action) for change in diff.changes] == [
        ("create.txt", "created"),
        ("delete.txt", "deleted"),
        ("modify.txt", "modified"),
    ]


def test_path_mapper_rejects_excluded_path(tmp_path: Path):
    config = load_config(_fixture(tmp_path).config)
    mapper = PathMapper(config=config)

    assert mapper.source_path("pkg/module.py") == ("internal/demo/pkg/module.py")
    with pytest.raises(ImportRequestError, match="excluded or unmapped"):
        mapper.source_path("private.txt")


def test_cli_import_change_writes_json_report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'cli'\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    main(
        [
            "import-change",
            str(paths.config),
            "--public-base",
            str(paths.public_base),
            "--public-head",
            str(public_head),
            "--source-base",
            str(paths.source_base),
            "--destination",
            str(destination),
            "--json",
        ],
    )

    data = cast(dict[str, object], json.loads(capsys.readouterr().out))
    changes = data["changes"]
    assert isinstance(changes, list)
    assert isinstance(changes[0], dict)
    first_change = cast(dict[str, object], changes[0])
    assert first_change["public"] == "pkg/module.py"
    assert first_change["source"] == "internal/demo/pkg/module.py"


def test_cli_import_change_mismatch_exits_three(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    paths = _fixture(tmp_path)
    bad_base = _copy_tree(paths.public_base, tmp_path / "bad-public-base")
    (bad_base / "README.md").write_text("stale\n", encoding="utf-8")

    code = main(
        [
            "import-change",
            str(paths.config),
            "--public-base",
            str(bad_base),
            "--public-head",
            str(paths.public_base),
            "--source-base",
            str(paths.source_base),
            "--destination",
            str(_copy_tree(paths.source_base, tmp_path / "destination")),
        ],
    )

    assert code == 3
    assert "public base" in capsys.readouterr().err


def test_cli_import_change_no_verify_warns(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    paths = _fixture(tmp_path)

    main(
        [
            "import-change",
            str(paths.config),
            "--public-base",
            str(paths.public_base),
            "--public-head",
            str(paths.public_base),
            "--source-base",
            str(paths.source_base),
            "--destination",
            str(_copy_tree(paths.source_base, tmp_path / "destination")),
            "--no-verify",
        ],
    )

    assert "--no-verify disables" in capsys.readouterr().err


def test_importer_type_exposes_plan_boundary(tmp_path: Path):
    paths = _fixture(tmp_path)
    importer = ChangeRequestImporter(
        config=load_config(paths.config),
        public_base=paths.public_base,
        public_head=paths.public_base,
        source_base=paths.source_base,
        destination=_copy_tree(paths.source_base, tmp_path / "destination"),
    )

    assert importer.plan().changes == ()


def test_merge_import_matches_strict_when_source_has_no_drift(tmp_path: Path):
    """With no source drift, merge import reproduces the strict result exactly."""
    paths = _fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    new_file = public_head / "pkg/new.py"
    new_file.write_text("VALUE = 'new'\n", encoding="utf-8")
    new_file.chmod(0o755)
    (public_head / "README.md").unlink()

    def run(*, merge_import: bool) -> Path:
        destination = _copy_tree(
            paths.source_base,
            tmp_path / ("merge" if merge_import else "strict"),
        )
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=destination,
                merge_import=merge_import,
            ),
        )
        return destination

    strict = run(merge_import=False)
    merged = run(merge_import=True)

    assert TreeSnapshot.from_root(strict) == TreeSnapshot.from_root(merged)


def test_strict_import_rejects_source_ahead_of_public_base(tmp_path: Path):
    """Strict import fails when the source already carries the change."""
    paths = _fixture(tmp_path)
    source_file = paths.source_base / "internal/demo/pkg/module.py"
    source_file.write_text(
        "from internal.demo import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )

    with pytest.raises(ImportRequestError, match="does not reproduce public base"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=_copy_tree(paths.source_base, tmp_path / "destination"),
            ),
        )


def test_merge_import_skips_change_already_applied_in_source(tmp_path: Path):
    """Merge import treats a source already at head as a no-op."""
    paths = _fixture(tmp_path)
    source_file = paths.source_base / "internal/demo/pkg/module.py"
    source_file.write_text(
        "from internal.demo import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [change.outcome for change in result.changes] == ["skipped"]
    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == "from internal.demo import api\nVALUE = 'head'\n"


def test_merge_import_three_way_merges_independent_drift(tmp_path: Path):
    """Merge import folds public head into independently drifted source."""
    paths = _fixture(tmp_path)
    source_file = paths.source_base / "internal/demo/pkg/module.py"
    source_file.write_text(
        "from internal.demo import api\nVALUE = 'base'\n\n\ndef helper():\n"
        "    pass\n\n\ndef local_only():\n    return 1\n",
        encoding="utf-8",
    )
    public_base = _copy_tree(paths.public_base, tmp_path / "public-base-merge")
    (public_base / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'base'\n\n\ndef helper():\n"
        "    pass\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n\n\ndef helper():\n"
        "    pass\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [change.outcome for change in result.changes] == ["merged"]
    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == (
        "from internal.demo import api\nVALUE = 'head'\n\n\ndef helper():\n    pass\n"
        "\n\ndef local_only():\n    return 1\n"
    )


# The wide gap between the overridable lines lets one edit near the top and another near
# the bottom three-way-merge cleanly (non-overlapping hunks).
def _numbered_module(*, first: str | None = None, last: str | None = None) -> str:
    """Return a 20-line module body; override the first/last data line."""
    lines = ["from internal.demo import api", *(f"L{i} = {i}" for i in range(20))]
    if first is not None:
        lines[1] = first
    if last is not None:
        lines[-1] = last
    return "\n".join(lines) + "\n"


def test_merge_import_replaces_symlink_target_without_writing_through(tmp_path: Path):
    """A drifted symlink at the destination is replaced, not written through.

    Strict import deletes a symlink target before writing; the merge path must
    hold the same contract, or a clean three-way merge writes through the link
    and mutates its referent instead of restoring the intended regular file.
    """
    paths = _fixture(tmp_path)
    public_base = _copy_tree(paths.public_base, tmp_path / "public-base-merge")
    (public_base / "pkg/module.py").write_text(
        _numbered_module().replace("from internal.demo", "from copybarista.public"),
        encoding="utf-8",
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        _numbered_module(first="L0 = 'head'").replace(
            "from internal.demo",
            "from copybarista.public",
        ),
        encoding="utf-8",
    )
    # Source drifts the bottom line; head drifts the top line -> clean merge.
    (paths.source_base / "internal/demo/pkg/module.py").write_text(
        _numbered_module(last="L19 = 'srcdrift'"),
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")
    # Destination drift: the imported module became an in-tree symlink.
    module = destination / "internal/demo/pkg/module.py"
    referent = destination / "internal/demo/pkg/other.py"
    referent.write_text("REFERENT UNTOUCHED\n", encoding="utf-8")
    module.unlink()
    module.symlink_to("other.py")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [change.outcome for change in result.changes] == ["merged"]
    assert not module.is_symlink()
    assert module.is_file()
    body = module.read_text(encoding="utf-8")
    assert "L0 = 'head'" in body
    assert "L19 = 'srcdrift'" in body
    # The symlink's former referent must be untouched.
    assert referent.read_text(encoding="utf-8") == "REFERENT UNTOUCHED\n"


def test_merge_import_type_change_matches_strict(tmp_path: Path):
    """A symlink->file type change force-propagates head, matching strict.

    A type change is not text-mergeable: the merge path must route it to the
    same force-propagation strict uses, not diff3 the file bytes against an
    empty base (which manufactures a spurious conflict).
    """
    paths = _fixture(tmp_path)
    # Base and source have pkg/x as a symlink; head replaces it with a file.
    for tree in (paths.public_base, paths.source_base / "internal/demo"):
        (tree / "pkg/real.txt").write_text("real\n", encoding="utf-8")
        (tree / "pkg/x").symlink_to("real.txt")
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/x").unlink()
    (public_head / "pkg/x").write_text("now a regular file\n", encoding="utf-8")

    def run(*, merge_import: bool) -> Path:
        destination = _copy_tree(
            paths.source_base,
            tmp_path / ("merge" if merge_import else "strict"),
        )
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=destination,
                merge_import=merge_import,
            ),
        )
        return destination

    strict = run(merge_import=False)
    merged = run(merge_import=True)

    assert TreeSnapshot.from_root(strict) == TreeSnapshot.from_root(merged)
    x = merged / "internal/demo/pkg/x"
    assert not x.is_symlink()
    assert x.read_text(encoding="utf-8") == "now a regular file\n"


def test_merge_import_regex_groups_reverse_only_rewrites_module_tokens(tmp_path: Path):
    """A ``regex_groups`` reverse rewrites module tokens, never lookalikes.

    The reverse of ``widget`` -> ``acme.internal.widget`` must rewrite the real
    module references (``from widget``, ``widget.x``) yet leave intact every
    public ``widget`` that is not a module token: an identifier substring
    (``widget_state``), a dotfile (``.widget``), and prose (``a widget model``).
    The source drifts so the merge path runs a full reverse rather than the
    skipped fast path -- exercising the bug class that a plain ``str.replace``
    reverse silently corrupts.
    """
    paths = _regex_groups_fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from widget import api\n"
        "HEAD = 1\n"
        "x = widget.providers.load()\n"
        "self.widget_state = 'base'\n"
        'rules = root / ".widget" / "rules"\n'
        '"""Configure a widget model here."""\n',
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [change.outcome for change in result.changes] == ["merged"]
    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == (
        "from acme.internal.widget import api\n"
        "HEAD = 1\n"
        "x = acme.internal.widget.providers.load()\n"
        "self.widget_state = 'base'\n"
        'rules = root / ".widget" / "rules"\n'
        '"""Configure a widget model here."""\n'
        "LOCAL = 9\n"
    )


def test_import_overlapping_namespace_transforms_do_not_double_prefix(tmp_path: Path):
    """Reversing a dotted + bare namespace pair never doubles the source prefix.

    Mirrors the wesearch config: a dotted ``loop.pkg.${s}`` <-> ``pkg.${s}`` rule
    plus a bare unanchored ``loop.pkg`` <-> ``pkg`` mop-up rule. Forward, the
    dotted rule runs first and the bare rule only catches leftovers. Reversing
    naively (each rule applied to the previous rule's output) makes the bare
    reverse rewrite ``pkg.x`` -> ``loop.pkg.x`` and the dotted reverse then match
    ``pkg.x`` inside it, producing ``loop.loop.pkg.x``. The reverse must instead
    rewrite each public token exactly once.

    Runs under ``merge_import`` -- the mode the sync automation uses
    (``scripts/sync_import_change.py`` passes ``--merge-import``), which skips
    the strict-mode injective guard and whole-tree re-export check. That is the
    exact path that shipped the doubled-namespace-prefix import PR.
    """
    source_base = tmp_path / "source-base"
    source_project = source_base / "internal/demo"
    (source_project / "pkg").mkdir(parents=True)
    (source_project / "pkg/module.py").write_text(
        "from loop.acme.errors import FetchError\n"
        "from loop.acme.fetch import fetch\n"
        'data_dir = home("loop.acme")\n',
        encoding="utf-8",
    )
    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    (public_base / "pkg/module.py").write_text(
        "from acme.errors import FetchError\n"
        "from acme.fetch import fetch\n"
        'data_dir = home("acme")\n',
        encoding="utf-8",
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from acme.errors import FetchError\n"
        "from acme.fetch import fetch\n"
        "from acme.paper import PaperRecord\n"
        'data_dir = home("acme")\n',
        encoding="utf-8",
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "loop.acme.${s}"
        after = "acme.${s}"
        regex_groups = { s = "[A-Za-z_]" }
        required = false

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "loop.acme"
        after = "acme"
        required = false
        """,
        encoding="utf-8",
    )
    destination = _copy_tree(source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == (
        "from loop.acme.errors import FetchError\n"
        "from loop.acme.fetch import fetch\n"
        "from loop.acme.paper import PaperRecord\n"
        'data_dir = home("loop.acme")\n'
    )


class _FixturePaths:
    def __init__(self, *, config: Path, public_base: Path, source_base: Path) -> None:
        self.config = config
        self.public_base = public_base
        self.source_base = source_base


def _regex_groups_fixture(tmp_path: Path) -> _FixturePaths:
    """Build a fixture using Copybara-style ``regex_groups`` namespace rewrites."""
    source_base = tmp_path / "source-base"
    source_project = source_base / "internal/demo"
    (source_project / "pkg").mkdir(parents=True)
    (source_project / "pkg/module.py").write_text(
        "from acme.internal.widget import api\n"
        "x = acme.internal.widget.providers.load()\n"
        "self.widget_state = 'base'\n"
        'rules = root / ".widget" / "rules"\n'
        '"""Configure a widget model here."""\n'
        "LOCAL = 9\n",
        encoding="utf-8",
    )
    public_base = tmp_path / "public-base"
    (public_base / "pkg").mkdir(parents=True)
    (public_base / "pkg/module.py").write_text(
        "from widget import api\n"
        "x = widget.providers.load()\n"
        "self.widget_state = 'base'\n"
        'rules = root / ".widget" / "rules"\n'
        '"""Configure a widget model here."""\n',
        encoding="utf-8",
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "acme.internal.widget.${s}"
        after = "widget.${s}"
        regex_groups = { s = "[A-Za-z_]" }
        required = false

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "from acme.internal.widget "
        after = "from widget "
        required = false
        """,
        encoding="utf-8",
    )
    return _FixturePaths(
        config=config,
        public_base=public_base,
        source_base=source_base,
    )


def test_merge_import_reports_conflicting_drift(tmp_path: Path):
    """Merge import raises and lists files whose drift conflicts with head."""
    paths = _fixture(tmp_path)
    source_file = paths.source_base / "internal/demo/pkg/module.py"
    source_file.write_text(
        "from internal.demo import api\nVALUE = 'local'\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")
    original = (destination / "internal/demo/pkg/module.py").read_text(encoding="utf-8")

    with pytest.raises(ImportRequestError, match=r"pkg/module\.py") as excinfo:
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=destination,
                merge_import=True,
            ),
        )

    assert "conflict" in str(excinfo.value).lower()
    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == original


def test_merge_import_preserves_executable_bit_on_merged_file(tmp_path: Path):
    """A clean merge carries the public head's executable bit to the source."""
    paths = _fixture(tmp_path)
    source_file = paths.source_base / "internal/demo/pkg/module.py"
    source_file.write_text(
        "from internal.demo import api\nVALUE = 'base'\n\n\ndef helper():\n"
        "    pass\n\n\ndef local_only():\n    return 1\n",
        encoding="utf-8",
    )
    public_base = _copy_tree(paths.public_base, tmp_path / "public-base-merge")
    (public_base / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'base'\n\n\ndef helper():\n"
        "    pass\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    head_file = public_head / "pkg/module.py"
    head_file.write_text(
        "from copybarista.public import api\nVALUE = 'head'\n\n\ndef helper():\n"
        "    pass\n",
        encoding="utf-8",
    )
    head_file.chmod(0o755)
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [change.outcome for change in result.changes] == ["merged"]
    imported = destination / "internal/demo/pkg/module.py"
    assert stat.S_IMODE(imported.stat().st_mode) & stat.S_IXUSR


def test_merge_import_rolls_back_earlier_merge_on_later_conflict(tmp_path: Path):
    """A conflict in one file rolls back a cleanly merged earlier file."""
    paths = _fixture(tmp_path)
    (paths.source_base / "internal/demo/pkg/clean.py").write_text(
        "from internal.demo import api\nVALUE = 'base'\n\n\ndef helper():\n"
        "    pass\n\n\ndef local_only():\n    return 1\n",
        encoding="utf-8",
    )
    (paths.source_base / "internal/demo/pkg/module.py").write_text(
        "from internal.demo import api\nVALUE = 'local'\n",
        encoding="utf-8",
    )
    public_base = _copy_tree(paths.public_base, tmp_path / "public-base-merge")
    (public_base / "pkg/clean.py").write_text(
        "from copybarista.public import api\nVALUE = 'base'\n\n\ndef helper():\n"
        "    pass\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    # clean.py merges cleanly (head edits a region the source did not touch).
    (public_head / "pkg/clean.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n\n\ndef helper():\n"
        "    pass\n",
        encoding="utf-8",
    )
    # module.py conflicts (both sides edited the same line).
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")
    clean_before = (destination / "internal/demo/pkg/clean.py").read_text(
        encoding="utf-8",
    )

    with pytest.raises(ImportRequestError, match="conflict"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=destination,
                merge_import=True,
            ),
        )

    assert (destination / "internal/demo/pkg/clean.py").read_text(
        encoding="utf-8",
    ) == clean_before


def test_merge_import_does_not_write_or_reformat_conflict_markers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """A conflicting merge never writes marker bytes or reformats them.

    Conflict-marker text is invalid source; the import rolls back regardless, so
    it must not reach the destination or the ruff reformat pass.
    """
    paths = _fixture(tmp_path)
    (paths.source_base / "internal/demo/pkg/module.py").write_text(
        "from internal.demo import api\nVALUE = 'local'\n",
        encoding="utf-8",
    )
    public_base = _copy_tree(paths.public_base, tmp_path / "public-base-merge")
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")
    module = destination / "internal/demo/pkg/module.py"
    module_before = module.read_text(encoding="utf-8")

    def fail_reformat(self: object, *, change: object, target: Path) -> None:
        del self, change, target
        raise AssertionError("reformat must not run on a conflicting merge")

    monkeypatch.setattr(
        ChangeRequestImporter,
        "_reformat_imported_source",
        fail_reformat,
    )

    with pytest.raises(ImportRequestError, match="conflict"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=destination,
                merge_import=True,
            ),
        )

    body = module.read_text(encoding="utf-8")
    assert "<<<<<<<" not in body
    assert body == module_before


def test_merge_import_propagates_delete_despite_source_drift(tmp_path: Path):
    """A public-head deletion is force-propagated even when the source drifted."""
    # No transform: the deleted module is the only file a required one would match,
    # so the imported tree could not export at all.
    paths = _fixture(tmp_path, with_transform=False)
    (paths.source_base / "internal/demo/pkg/module.py").write_text(
        "from internal.demo import api\nVALUE = 'local'\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").unlink()
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [change.action for change in result.changes] == ["deleted"]
    assert not (destination / "internal/demo/pkg/module.py").exists()


def test_merge_import_raises_on_binary_conflict(tmp_path: Path):
    """A drifted binary file that cannot be diff3-merged raises, not corrupts."""
    paths = _fixture(tmp_path, with_transform=False)
    (paths.source_base / "internal/demo/pkg/module.py").write_bytes(
        b"\x00\x01LOCAL\x02\x03\n",
    )
    public_base = _copy_tree(paths.public_base, tmp_path / "public-base-bin")
    (public_base / "pkg/module.py").write_bytes(b"\x00\x01BASE\x02\x03\n")
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_bytes(b"\x00\x01HEAD\x02\x03\n")
    destination = _copy_tree(paths.source_base, tmp_path / "destination")
    original = (destination / "internal/demo/pkg/module.py").read_bytes()

    with pytest.raises(ImportRequestError):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=destination,
                merge_import=True,
            ),
        )

    assert (destination / "internal/demo/pkg/module.py").read_bytes() == original


@pytest.mark.parametrize(
    ("current", "base", "incoming"),
    [
        # Clean merge: each side edits a different region.
        (b"a\nLOCAL\nc\nx\ny\n", b"a\nb\nc\nx\ny\n", b"a\nb\nc\nP\ny\n"),
        # Conflict: both sides edit the same line differently.
        (b"a\nLOCAL\nc\n", b"a\nb\nc\n", b"a\nPUBLIC\nc\n"),
        # No-op incoming: incoming equals base, source drifted.
        (b"a\nLOCAL\nc\n", b"a\nb\nc\n", b"a\nb\nc\n"),
        # Conflict with surrounding context on both sides.
        (b"x\ny\nLOCAL\nz\nw\n", b"x\ny\nb\nz\nw\n", b"x\ny\nPUB\nz\nw\n"),
        # Both sides made the same change, and the source drifted elsewhere.
        (b"a\nSAME\nc\nd\nLOCAL\n", b"a\nb\nc\nd\ne\n", b"a\nSAME\nc\nd\ne\n"),
        # Conflict whose sides share their first line.
        (b"a\nX\nY\nc\n", b"a\nb\nc\n", b"a\nX\nZ\nc\n"),
        # Conflict whose base is a line shaped like the separator.
        (b"a\nLOCAL\nc\n", b"a\n=======\nc\n", b"a\nPUBLIC\nc\n"),
        # Conflict whose public side is a line shaped like a base marker.
        (b"a\nLOCAL\nc\n", b"a\nb\nc\n", b"a\n||||||| base\nc\n"),
    ],
)
def test_three_way_merge_byte_matches_diff3(
    current: bytes,
    base: bytes,
    incoming: bytes,
    tmp_path: Path,
) -> None:
    """``_three_way_merge`` reproduces ``diff3 -m -E`` byte-for-byte.

    Copybara merges with ``diff3 -m -E origin baseline destination``
    (``CommandLineDiffUtil``); this pins our ``git merge-file`` invocation to
    its orientation, labels, and conflict markers. Inputs are
    newline-terminated -- the domain of exported source files (ruff enforces a
    final newline). The two engines can still align a hunk differently when
    repeated lines make the diff ambiguous: 44 of 3,000 random merges of
    0-8 lines drawn from 5 letters did.
    """
    diff3 = shutil.which("diff3")
    if diff3 is None:
        pytest.skip("diff3 is unavailable")
    assert diff3 is not None
    incoming_path = tmp_path / "incoming"
    base_path = tmp_path / "base"
    current_path = tmp_path / "current"
    incoming_path.write_bytes(incoming)
    base_path.write_bytes(base)
    current_path.write_bytes(current)
    expected = subprocess.run(  # noqa: S603 -- fixed argv from shutil.which, no shell.
        [
            diff3,
            "-m",
            "-E",
            "-L",
            "public",
            "-L",
            "base",
            "-L",
            "source",
            str(incoming_path),
            str(base_path),
            str(current_path),
        ],
        capture_output=True,
        check=False,
    )

    merged, conflicted = _three_way_merge(current=current, base=base, incoming=incoming)

    assert merged == expected.stdout
    assert conflicted == (expected.returncode == 1)


def _fixture(
    tmp_path: Path,
    *,
    source_root: str = "internal/demo",
    destination_prefix: str = "",
    include_strip_block: bool = False,
    include_strip_block_noop: bool = False,
    with_transform: bool = True,
) -> _FixturePaths:
    source_base = tmp_path / "source-base"
    source_project = source_base / source_root if source_root else source_base
    source_project.mkdir(parents=True)
    (source_project / "pkg").mkdir()
    (source_project / "pkg/module.py").write_text(
        "from internal.demo import api\nVALUE = 'base'\n",
        encoding="utf-8",
    )
    readme = (
        "public readme\n<!-- internal:start -->\nprivate\n<!-- internal:end -->\n"
        if include_strip_block
        else "public readme\n"
    )
    (source_project / "README.md").write_text(readme, encoding="utf-8")

    public_base = tmp_path / "public-base"
    public_project = (
        public_base / destination_prefix if destination_prefix else public_base
    )
    public_project.mkdir(parents=True)
    (public_project / "pkg").mkdir(parents=True)
    (public_project / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'base'\n",
        encoding="utf-8",
    )
    (public_base / "README.md").write_text("public readme\n", encoding="utf-8")

    config = tmp_path / "copy.barista.toml"
    transform_path = f"{destination_prefix + '/' if destination_prefix else ''}pkg/*.py"
    replace_transform = (
        f"""
        [[transform]]
        type = "replace"
        path = "{transform_path}"
        before = "from internal.demo"
        after = "from copybarista.public"
        """
        if with_transform
        else ""
    )
    strip_block = (
        """
        [[transform]]
        type = "strip_block"
        path = "README.md"
        start = "<!-- internal:start -->"
        end = "<!-- internal:end -->"
        """
        if include_strip_block
        else ""
    )
    # A strip_block whose glob matches the .py module, which contains no block
    # markers: the transform is a no-op on it.
    if include_strip_block_noop:
        strip_block += f"""
        [[transform]]
        type = "strip_block"
        path = "{destination_prefix + "/" if destination_prefix else ""}pkg/*.py"
        start = "# copybarista:internal:start"
        end = "# copybarista:internal:end"
        required = false
        """
    moves = (
        f"""
        [[files.moves]]
        path = ""
        destination = "{destination_prefix}"

        [[files.moves]]
        path = "{destination_prefix}/README.md"
        destination = "README.md"
        """
        if destination_prefix
        else ""
    )
    config.write_text(
        f"""
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "{source_root}"

        [files]
        include = ["**"]
        exclude = ["private.txt"]
        {moves}
        {replace_transform}
        {strip_block}
        """,
        encoding="utf-8",
    )
    return _FixturePaths(
        config=config,
        public_base=public_base,
        source_base=source_base,
    )


def test_merge_import_strip_block_reexports_to_public_head(tmp_path: Path):
    """Merge import of a strip_block edit reproduces the public head.

    Exercises the full merge path -- export source, three-way merge, reverse by
    re-insertion, write, and the re-export gate -- for a public edit to a file
    carrying a source-only block. The imported source must both keep the block
    and, when re-exported, byte-match the public head (asserted by the gate,
    which now runs in merge mode too). A wrong re-insertion offset would make the
    gate fail.
    """
    paths = _fixture(tmp_path, include_strip_block=True)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "README.md").write_text("public edit\n", encoding="utf-8")
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    imported = (destination / "internal/demo/README.md").read_text(encoding="utf-8")
    assert imported == (
        "public edit\n<!-- internal:start -->\nprivate\n<!-- internal:end -->\n"
    )


def test_reinsert_gate_rejects_public_edit_that_disturbs_stripped_region(
    tmp_path: Path,
):
    """A public edit that disturbs a stripped region fails the re-insert gate.

    When a public edit rewrites the context around a source-only block (here it
    introduces a stray start marker), re-inserting the source region can no
    longer strip back to the incoming public text. The per-file re-insert gate
    must reject this rather than write a source tree whose export has drifted.
    Exercises the real reversal path (no monkeypatch) in merge mode, which has no
    whole-tree public-head check of its own.
    """
    paths = _fixture(tmp_path, include_strip_block=True)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    # The public author writes a line that itself contains the start marker,
    # with no matching end marker: re-inserting the source block then re-stripping
    # cannot reproduce this public text.
    (public_head / "README.md").write_text(
        "public edit <!-- internal:start --> oops\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")
    original = (destination / "internal/demo/README.md").read_text(encoding="utf-8")

    with pytest.raises(ImportRequestError, match=r"strip marker|stripped region"):
        import_change_request(
            ImportRequest(
                config=load_config(paths.config),
                public_base=paths.public_base,
                public_head=public_head,
                source_base=paths.source_base,
                destination=destination,
                merge_import=True,
            ),
        )

    # On failure the destination must be rolled back, never left drifted.
    assert (destination / "internal/demo/README.md").read_text(
        encoding="utf-8",
    ) == original


def _copy_tree(source: Path, destination: Path) -> Path:
    shutil.copytree(source, destination, symlinks=True)
    return destination


# The package ships under a whole-tree ``[[files.moves]]`` to ``pub``; an out-of-prefix
# repo-root path (``typings/brotli/...``) exists in the public tree but has no
# ``[[files.copy]]`` and matches no move -- i.e. it is UNMAPPED, the ``typings/brotli``
# class left behind when an export mapping is dropped from config. Mirrors Copybara,
# where such a path matches no ``core.move`` rule and keeps its identical path on both
# sides.
def _unmapped_fixture(tmp_path: Path) -> _FixturePaths:
    """Build a fixture with a path that maps to no config rule."""
    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/module.py").write_text(
        "VALUE = 'base'\n",
        encoding="utf-8",
    )
    public_base = tmp_path / "public-base"
    (public_base / "pub/pkg").mkdir(parents=True)
    (public_base / "pub/pkg/module.py").write_text("VALUE = 'base'\n", encoding="utf-8")
    (public_base / "typings/brotli").mkdir(parents=True)
    (public_base / "typings/brotli/__init__.pyi").write_text(
        "MODE_GENERIC: int\n",
        encoding="utf-8",
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]

        [[files.moves]]
        path = ""
        destination = "pub"
        """,
        encoding="utf-8",
    )
    return _FixturePaths(
        config=config,
        public_base=public_base,
        source_base=source_base,
    )


def test_source_path_maps_prefixed_path_and_leaves_unmapped_as_identity(tmp_path: Path):
    """An unmapped public path resolves to its identical path, never raising.

    Mirrors Copybara's ``CopyOrMove``: a path matching no relocation is untouched
    (its source path equals its public path). A prefixed path still maps back
    through the prefix. Regression: ``PathMapper.source_path`` raised
    ``excluded or unmapped`` on the out-of-prefix path, wedging import.
    """
    paths = _unmapped_fixture(tmp_path)
    mapper = PathMapper(config=load_config(paths.config))

    assert mapper.source_path("pub/pkg/module.py") == "internal/demo/pkg/module.py"
    assert (
        mapper.source_path("typings/brotli/__init__.pyi")
        == "typings/brotli/__init__.pyi"
    )


def test_merge_import_propagates_delete_of_unmapped_path(tmp_path: Path):
    """Deleting an unmapped public path imports as a no-op, not an error.

    The ``typings/brotli`` class: the path is gone from source already, so its
    public deletion has nothing to remove on the source side. Copybara's reverse
    handles this cleanly (unmatched ``core.move``); our importer must too.
    """
    paths = _unmapped_fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "typings/brotli/__init__.pyi").unlink()
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    # The deletion targets a path absent from source: a no-op that must not raise
    # and must leave the source tree untouched.
    assert [change.action for change in result.changes] == ["deleted"]
    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == "VALUE = 'base'\n"


# A tree the export stopped shipping because its source moved elsewhere in the
# monorepo: an edit landing in the public copy before that copy is deleted must
# reach the new home, not the stale identity path.
def _relocated_fixture(tmp_path: Path) -> _FixturePaths:
    """Build a fixture whose public ``typings/`` now lives at ``shared/stubs``."""
    paths = _unmapped_fixture(tmp_path)
    (paths.source_base / "shared/stubs/brotli").mkdir(parents=True)
    (paths.source_base / "shared/stubs/brotli/__init__.pyi").write_text(
        "MODE_TEXT: int\n\nMODE_GENERIC: int\n",
        encoding="utf-8",
    )
    paths.config.write_text(
        paths.config.read_text(encoding="utf-8")
        + """
        [[files.relocated]]
        public = "typings"
        source = "shared/stubs"
        """,
        encoding="utf-8",
    )
    return paths


def test_source_path_maps_a_relocated_tree_to_its_new_home(tmp_path: Path):
    mapper = PathMapper(config=load_config(_relocated_fixture(tmp_path).config))

    assert (
        mapper.source_path("typings/brotli/__init__.pyi")
        == "shared/stubs/brotli/__init__.pyi"
    )
    assert mapper.source_path("pub/pkg/module.py") == "internal/demo/pkg/module.py"


def test_merge_import_lands_a_relocated_edit_at_its_new_home(tmp_path: Path):
    """The source's copy drifted (``MODE_TEXT``); the public edit merges onto it."""
    paths = _relocated_fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "typings/brotli/__init__.pyi").write_text(
        "MODE_GENERIC: int\n\nMODE_FONT: int\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [change.source for change in result.changes] == [
        "shared/stubs/brotli/__init__.pyi",
    ]
    merged = (destination / "shared/stubs/brotli/__init__.pyi").read_text()
    assert "MODE_TEXT: int" in merged
    assert "MODE_FONT: int" in merged
    assert not (destination / "typings").exists()


def test_source_path_prefers_the_first_matching_relocation(tmp_path: Path):
    """A narrower entry listed first wins, e.g. a package's own stub override."""
    paths = _relocated_fixture(tmp_path)
    text = paths.config.read_text(encoding="utf-8")
    paths.config.write_text(
        text.replace(
            "[[files.relocated]]",
            '[[files.relocated]]\n        public = "typings/torch"\n'
            '        source = "internal/demo/.export/typings/torch"\n\n'
            "        [[files.relocated]]",
            1,
        ),
        encoding="utf-8",
    )
    mapper = PathMapper(config=load_config(paths.config))

    assert (
        mapper.source_path("typings/torch/__init__.pyi")
        == "internal/demo/.export/typings/torch/__init__.pyi"
    )
    assert (
        mapper.source_path("typings/brotli/__init__.pyi")
        == "shared/stubs/brotli/__init__.pyi"
    )


def test_source_path_prefers_a_move_that_still_ships_the_tree(tmp_path: Path):
    """A ``[[files.moves]]`` back-move still exports the path, so it owns it."""
    paths = _relocated_fixture(tmp_path)
    paths.config.write_text(
        paths.config.read_text(encoding="utf-8").replace(
            "[[files.relocated]]",
            '[[files.moves]]\n        path = "pub/typings"\n'
            '        destination = "typings"\n\n'
            "        [[files.relocated]]",
            1,
        ),
        encoding="utf-8",
    )
    mapper = PathMapper(config=load_config(paths.config))

    assert (
        mapper.source_path("typings/brotli/__init__.pyi")
        == "internal/demo/typings/brotli/__init__.pyi"
    )


def test_merge_import_creates_a_relocated_file_at_its_new_home(tmp_path: Path):
    paths = _relocated_fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "typings/zstd").mkdir()
    (public_head / "typings/zstd/__init__.pyi").write_text("LEVEL: int\n")
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert (
        destination / "shared/stubs/zstd/__init__.pyi"
    ).read_text() == "LEVEL: int\n"


def test_merge_import_drops_a_relocated_deletion(tmp_path: Path):
    """The export removing its stale copy must not delete the new home."""
    paths = _relocated_fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    shutil.rmtree(public_head / "typings")
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert (destination / "shared/stubs/brotli/__init__.pyi").is_file()


def test_config_rejects_a_relocated_entry_without_both_paths(tmp_path: Path):
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        source_root = "internal/demo"

        [[files.relocated]]
        public = "typings"
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=r"files\.relocated"):
        load_config(config)


def test_source_path_rejects_excluded_path_outside_prefix(tmp_path: Path):
    """An `exclude`d path outside `destination_prefix` is rejected, not identity.

    A path matching an `exclude` glob is deliberately kept out of the export, so
    it can never appear in a faithful public tree. If the public repo adds such a
    path, importing it must raise rather than silently write it at its identity
    source path. Regression: with a whole-tree move set, an out-of-prefix
    path that no move relocates returned its
    identity path WITHOUT consulting `self.matcher`, so an `exclude` glob matching
    an out-of-prefix path was dropped. The genuinely-unmapped case (no matching
    exclude, e.g. `typings/brotli`) must still resolve to identity -- only a path
    the config explicitly excludes is rejected.
    """
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]
        exclude = ["typings/secret/**"]

        [[files.moves]]
        path = ""
        destination = "pub"
        """,
        encoding="utf-8",
    )

    mapper = PathMapper(config=load_config(config))

    # Explicitly excluded out-of-prefix path added/modified: rejected.
    with pytest.raises(ImportRequestError, match="unmapped"):
        mapper.source_path("typings/secret/key.pyi")
    # DELETING an excluded path is a source-side no-op, not a rejection: it
    # resolves to identity so the whole import does not wedge (brotli class).
    assert mapper.source_path("typings/secret/key.pyi", action="deleted") == (
        "typings/secret/key.pyi"
    )
    # Unmapped-but-not-excluded out-of-prefix path: identity (brotli class).
    assert mapper.source_path("typings/brotli/__init__.pyi") == (
        "typings/brotli/__init__.pyi"
    )


def test_merge_import_propagates_delete_of_excluded_path(tmp_path: Path):
    """Deleting an EXCLUDED public path imports as a no-op, not a hard error.

    Regression: rejecting an excluded add/modify (so a faithful export's invariant
    holds) must NOT extend to deletions. ``plan()`` maps every change -- including
    deletes -- through ``source_path`` before the ``deleted`` action is handled, so
    a delete of an excluded path (e.g. a stale ``htmlcov/`` artifact removed
    upstream) would raise and wedge the entire import, the exact failure class the
    ``typings/brotli`` fix removed. The delete must resolve to identity and no-op
    on the absent source path.
    """
    config = tmp_path / "copy.barista.toml"
    config.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "internal/demo"

        [files]
        include = ["**"]
        exclude = ["htmlcov/**"]

        [[files.moves]]
        path = ""
        destination = "pub"
        """,
        encoding="utf-8",
    )
    public_base = tmp_path / "public-base"
    (public_base / "pub/pkg").mkdir(parents=True)
    (public_base / "pub/pkg/module.py").write_text("VALUE = 'base'\n", encoding="utf-8")
    (public_base / "htmlcov").mkdir()
    (public_base / "htmlcov/index.html").write_text("<html>\n", encoding="utf-8")
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "htmlcov/index.html").unlink()
    source_base = tmp_path / "source-base"
    (source_base / "internal/demo/pkg").mkdir(parents=True)
    (source_base / "internal/demo/pkg/module.py").write_text(
        "VALUE = 'base'\n",
        encoding="utf-8",
    )
    destination = _copy_tree(source_base, tmp_path / "destination")

    result = import_change_request(
        ImportRequest(
            config=load_config(config),
            public_base=public_base,
            public_head=public_head,
            source_base=source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert [change.action for change in result.changes] == ["deleted"]
    # The source tree is untouched: the excluded deletion targets an absent path.
    assert (destination / "internal/demo/pkg/module.py").read_text(
        encoding="utf-8",
    ) == "VALUE = 'base'\n"


def test_merge_import_applies_modify_of_unmapped_path_at_identity(tmp_path: Path):
    """Modifying an unmapped public path writes it at its identical source path.

    Copybara keeps an unmatched path at its identical location on both sides, so a
    public edit to ``typings/brotli`` lands at ``typings/brotli`` in source.
    """
    paths = _unmapped_fixture(tmp_path)
    # Source carries the unmapped path too (it is shipped, just unmapped by config).
    (paths.source_base / "typings/brotli").mkdir(parents=True)
    (paths.source_base / "typings/brotli/__init__.pyi").write_text(
        "MODE_GENERIC: int\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "typings/brotli/__init__.pyi").write_text(
        "MODE_GENERIC: int\nMODE_TEXT: int\n",
        encoding="utf-8",
    )
    destination = _copy_tree(paths.source_base, tmp_path / "destination")

    import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=destination,
            merge_import=True,
        ),
    )

    assert (destination / "typings/brotli/__init__.pyi").read_text(
        encoding="utf-8",
    ) == "MODE_GENERIC: int\nMODE_TEXT: int\n"


def _failed_walk(
    walk_root: Path,
    *,
    onerror: Callable[[OSError], None] | None = None,
) -> list[tuple[str, list[str], list[str]]]:
    """Simulate an unreadable child while preserving the walk root."""
    if onerror is None:
        raise AssertionError("walk must receive an error handler")
    onerror(PermissionError(walk_root / "blocked"))
    return []


def _importer(
    tmp_path: Path,
    *,
    files: dict[str, object] | None = None,
    transforms: tuple[Transform, ...] = (),
    merge_import: bool = False,
    source_root: str = "",
) -> ChangeRequestImporter:
    """Return an importer over empty trees under ``tmp_path``, with ``transforms``."""
    for name in ("public-base", "public-head", "source-base", "destination"):
        (tmp_path / name).mkdir()
    config = parse_config(
        {
            "workflow": {"source_root": source_root},
            "files": files or {"include": ["**"]},
        },
    )
    return ChangeRequestImporter(
        config=dataclasses.replace(config, transforms=transforms),
        public_base=tmp_path / "public-base",
        public_head=tmp_path / "public-head",
        source_base=tmp_path / "source-base",
        destination=tmp_path / "destination",
        merge_import=merge_import,
    )


_STRIP_BLOCK = Transform(
    id="sb",
    type="strip_block",
    path="m.py",
    start="# S",
    end="# E",
)
_UNCOMMENT = Transform(id="u", type="uncomment", path="m.py", start="# S", end="# E")


def test_tree_snapshot_refuses_a_root_that_is_no_directory(tmp_path: Path):
    with pytest.raises(ImportRequestError, match="Cannot snapshot tree root"):
        TreeSnapshot.from_root(tmp_path / "missing")


def test_tree_snapshot_skips_a_copybarista_metadata_file(tmp_path: Path):
    (tmp_path / ".copybarista").write_text("state\n", encoding="utf-8")
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")

    assert list(TreeSnapshot.from_root(tmp_path).entries) == ["a.txt"]


@pytest.mark.parametrize(
    ("files", "public", "action", "message"),
    [
        ({"include": ["**"]}, ".git/config", "modified", "excluded or unmapped"),
        (
            {"include": ["**"], "pyproject": {"delta": ".export/pyproject.delta.toml"}},
            "pyproject.toml",
            "deleted",
            r"rendered from \.export/pyproject\.delta\.toml and cannot be deleted",
        ),
        (
            {
                "include": ["**"],
                "moves": [{"path": "", "destination": "pkg"}],
                "copy": [
                    {
                        "source": "lib/util.py",
                        "destination": "util.py",
                        "include": ["*.txt"],
                    },
                ],
            },
            "util.py",
            "modified",
            "excluded or unmapped",
        ),
    ],
    ids=["metadata", "a deleted render", "a copy its include filters out"],
)
def test_path_mapper_refuses_a_path_no_rule_ships(
    files: dict[str, object],
    public: str,
    action: Literal["modified", "deleted"],
    message: str,
):
    mapper = PathMapper(
        config=parse_config({"workflow": {"source_root": ""}, "files": files}),
    )

    with pytest.raises(ImportRequestError, match=message):
        mapper.source_path(public, action=action)


def test_reformat_reruns_ruff_on_the_reversed_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[tuple[list[str], Path | None]] = []

    class _Runner:
        def run(self, argv: list[str], *, check: bool, cwd: Path | None) -> None:
            assert check is False
            calls.append((argv[1:], cwd))

    monkeypatch.setattr(import_request, "CommandRunner", _Runner)
    importer = _importer(
        tmp_path,
        transforms=(Transform(id="rf", type="ruff_format", path="."),),
    )

    importer._reformat_imported_source(
        change=ImportChange(public="pkg/m.py", source="src/m.py", action="modified"),
        target=importer.destination / "src/m.py",
    )

    assert calls == [
        (
            ["-m", "ruff", "check", "--fix", "--exit-zero", "--no-cache", "src/m.py"],
            importer.destination,
        ),
        (["-m", "ruff", "format", "--no-cache", "src/m.py"], importer.destination),
    ]


@pytest.mark.parametrize(
    ("transform", "skipped"),
    [
        (Transform(id="m", type="move", path="a", destination="b"), True),
        (Transform(id="r", type="ruff_format", path="."), True),
        (Transform(id="b", type="biome_format", path="."), True),
        (Transform(id="x", type="replace", path="m.py", before="a", after="b"), False),
        (
            Transform(
                id="f",
                type="replace",
                path="m.py",
                before="a",
                after="b",
                reversible=False,
            ),
            True,
        ),
    ],
    ids=["move", "ruff_format", "biome_format", "replace", "forward-only"],
)
def test_import_skips_moves_formatters_and_forward_only_rules(
    transform: Transform,
    skipped: bool,
) -> None:
    assert _not_reversed(transform) is skipped


def _rule(before: str, after: str, path: str = "m.py") -> Transform:
    return Transform(
        id=f"{before}>{after}",
        type="replace",
        path=path,
        before=before,
        after=after,
    )


_UNCOMMENT_LINE = Transform(
    id="u",
    type="uncomment",
    path="m.py",
    start="# copybarista:external",
)
_STRIP = Transform(
    id="s",
    type="strip_block",
    path="m.py",
    start="# copybarista:internal:start",
    end="# copybarista:internal:end",
)


@pytest.mark.parametrize(
    "middle",
    [
        Transform(id="rf", type="ruff_format", path="."),
        _rule("other", "o", path="other.py"),
        _UNCOMMENT_LINE,
        _STRIP,
    ],
    ids=["skipped", "unmatched", "uncomment", "strip_block"],
)
def test_reversal_passes_each_middle_rule_and_reverses_both_sides_of_it(
    tmp_path: Path,
    middle: Transform,
) -> None:
    importer = _importer(
        tmp_path,
        transforms=(_rule("alpha", "AA"), middle, _rule("gamma", "GG")),
    )

    assert (
        importer._reverse_content(
            public_path="m.py",
            source_path="m.py",
            data=b"AA GG\n",
        )
        == b"alpha gamma\n"
    )


@pytest.mark.parametrize(
    ("globstar", "reversed_text"),
    [("zero_or_more", b"alpha\n"), ("one_or_more", b"AA\n")],
)
def test_reversal_matches_paths_under_the_workflow_globstar(
    tmp_path: Path,
    globstar: Globstar,
    reversed_text: bytes,
) -> None:
    """Only ``zero_or_more`` lets ``**/*.py`` reach a root-level module."""
    importer = _importer(tmp_path, transforms=(_rule("alpha", "AA", path="**/*.py"),))
    importer = replace(importer, config=replace(importer.config, globstar=globstar))

    assert (
        importer._reverse_content(public_path="m.py", source_path="m.py", data=b"AA\n")
        == reversed_text
    )


@pytest.mark.parametrize(
    ("transforms", "with_source"),
    [
        ((_rule("alpha", "AA"),), False),
        ((_UNCOMMENT_LINE, _rule("alpha", "AA")), False),
        ((_STRIP, _rule("alpha", "AA")), False),
        ((_UNCOMMENT_LINE,), True),
        ((_STRIP,), True),
    ],
    ids=["final-run", "run-before-uncomment", "run-before-strip", "uncomment", "strip"],
)
def test_undecodable_public_text_names_the_public_path(
    tmp_path: Path,
    transforms: tuple[Transform, ...],
    with_source: bool,
) -> None:
    importer = _importer(tmp_path, transforms=transforms)
    if with_source:
        (importer.source_base / "src.py").write_text("kept\n", encoding="utf-8")

    with pytest.raises(ImportRequestError, match=r"not UTF-8: m\.py$"):
        importer._reverse_content(
            public_path="m.py",
            source_path="src.py",
            data=b"\xff\n",
        )


def test_reformat_reruns_biome_on_the_reversed_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[tuple[list[str], Path | None]] = []

    class _Runner:
        def run(
            self,
            argv: list[str],
            *,
            check: bool,
            cwd: Path | None,
        ) -> CommandResult:
            assert check is False
            calls.append((argv, cwd))
            return CommandResult(returncode=0, stdout="/npx/bin/biome\n", stderr="")

    monkeypatch.setattr(import_request, "CommandRunner", _Runner)
    importer = _importer(
        tmp_path,
        transforms=(
            Transform(id="rf", type="ruff_format", path="."),
            Transform(id="bf", type="biome_format", path="."),
        ),
    )
    (importer.destination / "biome.json").write_text(
        '{"$schema": "https://biomejs.dev/schemas/2.6.7/schema.json"}\n',
        encoding="utf-8",
    )

    def which(name: str) -> str:
        return f"/bin/{name}"

    monkeypatch.setattr(shutil, "which", which)

    importer._reformat_imported_source(
        change=ImportChange(public="web/a.ts", source="src/a.ts", action="modified"),
        target=importer.destination / "src/a.ts",
    )

    assert calls == [
        (
            [
                "/bin/npx",
                "--yes",
                "--package",
                "@biomejs/biome@2.6.7",
                "-c",
                "command -v biome",
            ],
            cache_dir() / "rekursiv-ai" / "copybarista",
        ),
        (
            [
                "/npx/bin/biome",
                "format",
                "--write",
                "--no-errors-on-unmatched",
                "src/a.ts",
            ],
            importer.destination,
        ),
    ]


def test_reformat_installs_biome_under_the_biome_lock_and_formats_outside_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    free_while_running: list[bool] = []

    class _Runner:
        def run(
            self,
            argv: list[str],
            *,
            check: bool,
            cwd: Path | None,
        ) -> CommandResult:
            del argv, check, cwd
            free_while_running.append(biome_lock_is_free())
            return CommandResult(returncode=0, stdout="/npx/bin/biome\n", stderr="")

    monkeypatch.setattr(import_request, "CommandRunner", _Runner)
    importer = _importer(
        tmp_path,
        transforms=(Transform(id="bf", type="biome_format", path="."),),
    )
    (importer.destination / "biome.json").write_text(
        '{"$schema": "https://biomejs.dev/schemas/2.6.7/schema.json"}\n',
        encoding="utf-8",
    )

    importer._reformat_imported_source(
        change=ImportChange(public="web/a.ts", source="src/a.ts", action="modified"),
        target=importer.destination / "src/a.ts",
    )

    assert free_while_running == [False, True]
    assert biome_lock_is_free()


def test_reformat_without_biome_settings_fails_the_import(tmp_path: Path):
    importer = _importer(
        tmp_path,
        transforms=(Transform(id="bf", type="biome_format", path="."),),
    )

    with pytest.raises(ImportRequestError, match=r"biome\.json"):
        importer._reformat_imported_source(
            change=ImportChange(public="a.ts", source="src/a.ts", action="modified"),
            target=importer.destination / "src/a.ts",
        )


def test_an_applied_change_reformats_the_file_it_wrote(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[str] = []

    class _Runner:
        def run(self, argv: list[str], *, check: bool, cwd: Path | None) -> None:
            del check, cwd
            calls.append(argv[-1])

    monkeypatch.setattr(import_request, "CommandRunner", _Runner)
    importer = _importer(
        tmp_path,
        transforms=(Transform(id="rf", type="ruff_format", path="."),),
    )
    (importer.public_head / "m.py").write_text("V = 1\n", encoding="utf-8")

    _ = importer._apply_change(
        ImportChange(public="m.py", source="src/m.py", action="created"),
    )

    assert (importer.destination / "src/m.py").read_text(encoding="utf-8") == "V = 1\n"
    assert calls == ["src/m.py", "src/m.py"]


# ``ns.dep`` is a regular package, ``ns.data`` a namespace package (no ``__init__.py``),
# and ``ns.tool`` a module: each is importable as ``ns.*``.
def _namespaced_importer(tmp_path: Path) -> ChangeRequestImporter:
    """Return an importer for ``ns/pkg`` beside the source's other ``ns`` modules."""
    importer = _importer(tmp_path, source_root="ns/pkg")
    for package in ("ns", "ns/dep", "ns/pkg"):
        (importer.destination / package).mkdir(exist_ok=True)
        (importer.destination / package / "__init__.py").write_text("")
    (importer.destination / "ns/data").mkdir()
    (importer.destination / "ns/tool.py").write_text("")
    return importer


def _write_source(importer: ChangeRequestImporter, text: str) -> Path:
    target = importer.destination / "ns/pkg/m.py"
    target.write_text(text, encoding="utf-8")
    return target


# Public is the source path less its ``ns/`` namespace; by default its text matches
# the reversed source, as it does whenever no rule rewrote the file.
def _check(
    importer: ChangeRequestImporter,
    target: Path,
    *,
    public: str | None = None,
) -> None:
    """Run the imported-Python check on ``target``, as an import writing it would."""
    source = target.relative_to(importer.destination).as_posix()
    importer._check_imported_python(
        change=ImportChange(
            public=source.removeprefix("ns/"),
            source=source,
            action="created",
        ),
        target=target,
        public=(
            target.read_text(encoding="utf-8") if public is None else public
        ).encode(),
    )


def test_import_refuses_a_reversal_that_breaks_python_syntax(tmp_path: Path) -> None:
    """A reverse rule matching inside a word turns a parsing file into a broken one.

    Checked whether or not the source has a namespace: the break is the rule's.
    """
    importer = _namespaced_importer(tmp_path)
    target = _write_source(importer, "V = 1\ndef through_ns.dep_and(): ...\n")

    with pytest.raises(
        ImportRequestError,
        match=(
            r"^reversing pkg/m\.py broke its Python syntax at line 2; public and the "
            r"source before it parse, so a reverse transform or a re-inserted "
            r"source-only line broke it$"
        ),
    ):
        _check(importer, target, public="V = 1\ndef through_dep_and(): ...\n")

    (tmp_path / "rootless").mkdir()
    rootless = _importer(tmp_path / "rootless")
    (rootless.destination / "m.py").write_text("def a.b(): ...\n")
    with pytest.raises(ImportRequestError, match=r"^reversing m\.py broke"):
        _check(rootless, rootless.destination / "m.py", public="def ab(): ...\n")


def test_import_accepts_a_source_that_did_not_parse_before_it(tmp_path: Path) -> None:
    """A source fragment that never parsed is not a break the reversal caused."""
    importer = _namespaced_importer(tmp_path)
    (importer.source_base / "ns/pkg").mkdir(parents=True)
    (importer.source_base / "ns/pkg/m.py").write_text('    "kept",\n')
    target = _write_source(importer, '    "kept",\n    "added",\n')

    _check(importer, target, public='"added",\n')


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("from dep import x\n", "dep"),
        ("import dep\n", "dep"),
        ("import os, dep.sub as d\n", "dep"),
        (
            (
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
                "    from dep.sub import x\n"
            ),
            "dep",
        ),
        ("import data.x\n", "data"),
        ("from tool import run\n", "tool"),
        ("import pkg\n", "pkg"),
    ],
    ids=[
        "from",
        "import",
        "dotted-in-list",
        "type-checking",
        "namespace-package",
        "module",
        "own-package",
    ],
)
def test_import_refuses_a_bare_import_of_a_source_sibling(
    tmp_path: Path,
    text: str,
    name: str,
) -> None:
    """A module the source spells ``ns.<name>`` must not land as bare ``<name>``.

    The import then runs the source's lint fixes on the file, and those act on
    what each import resolves to: an unmapped name is foreign there, so a fix
    can move a runtime-needed name under ``TYPE_CHECKING``. Refusing names the
    missing ``replace`` instead of letting that rewrite land.
    """
    importer = _namespaced_importer(tmp_path)
    target = _write_source(importer, text)

    with pytest.raises(
        ImportRequestError,
        match=(
            rf"^pkg/m\.py imports `{name}`, which the source spells `ns\.{name}`; "
            rf"add a replace transform from `ns\.{name}` to `{name}`$"
        ),
    ):
        _check(importer, target)


def test_import_refuses_a_bare_sibling_import_in_a_stub(tmp_path: Path) -> None:
    """A ``.pyi`` stub is checked as a module is: ruff fixes stubs too."""
    importer = _namespaced_importer(tmp_path)
    stub = importer.destination / "ns/pkg/m.pyi"
    stub.write_text("from dep import x\n", encoding="utf-8")

    with pytest.raises(ImportRequestError, match=r"^pkg/m\.pyi imports `dep`"):
        _check(importer, stub)


@pytest.mark.parametrize(
    "text",
    [
        "from ns.dep import x\nimport ns.dep\n",
        "from . import x\nfrom .dep import y\n",
        "import os\nfrom collections import abc\n",
        "def broken(:\n",
    ],
    ids=["mapped", "relative", "third-party", "unparsable"],
)
def test_import_accepts_every_other_import(tmp_path: Path, text: str) -> None:
    """Only a bare top-level name the source holds under ``ns`` is refused.

    Text public already failed to parse is left to the validation that follows:
    reversal did not break it, and no lint fix can rewrite it.
    """
    importer = _namespaced_importer(tmp_path)
    target = _write_source(importer, text)

    _check(importer, target)


def test_import_checks_sibling_imports_only_in_python_under_a_package_root(
    tmp_path: Path,
) -> None:
    """No namespace package, or a non-Python file, has no import spelling to map.

    A source root at the checkout root, or under a directory that is no
    package, leaves ``dep`` importable only as ``dep``.
    """
    for name, source_root in (("bare", ""), ("plain-dir", "internal/pkg")):
        (tmp_path / name).mkdir()
        rootless = _importer(tmp_path / name, source_root=source_root)
        for package in ("dep", "internal/dep", "internal/pkg"):
            (rootless.destination / package).mkdir(parents=True)
        # Even a checkout root that is itself a package names no namespace.
        (rootless.destination / "__init__.py").write_text("")
        (rootless.destination / "m.py").write_text("import dep\n")
        _check(rootless, rootless.destination / "m.py")

    (tmp_path / "namespaced").mkdir()
    importer = _namespaced_importer(tmp_path / "namespaced")
    notes = importer.destination / "ns/pkg/notes.md"
    # Neither a bare import nor invalid Python is checked outside a Python file.
    notes.write_text("import dep\ndef broken(:\n", encoding="utf-8")
    _check(importer, notes, public="V = 1\n")


_UNMAPPED_HEAD = "from dep import x\nV = 1\n"
_UNMAPPED_CHANGE = ImportChange(public="m.py", source="ns/pkg/m.py", action="modified")


def _reformatting_importer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ChangeRequestImporter, list[list[str]]]:
    """Return a namespaced importer that formats with ruff, and its recorded runs."""
    calls: list[list[str]] = []

    class _Runner:
        def run(self, argv: list[str], *, check: bool, cwd: Path | None) -> None:
            del check, cwd
            calls.append(argv)

    monkeypatch.setattr(import_request, "CommandRunner", _Runner)
    importer = _namespaced_importer(tmp_path)
    importer = replace(
        importer,
        config=replace(
            importer.config,
            transforms=(Transform(id="rf", type="ruff_format", path="."),),
        ),
    )
    (importer.public_head / "m.py").write_text(_UNMAPPED_HEAD, encoding="utf-8")
    return importer, calls


def test_an_applied_unmapped_sibling_import_fails_before_the_reformat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The write path refuses before ``ruff check --fix`` can touch the file."""
    importer, calls = _reformatting_importer(tmp_path, monkeypatch)

    with pytest.raises(ImportRequestError, match="imports `dep`"):
        _ = importer._apply_change(_UNMAPPED_CHANGE)

    assert calls == []


def test_a_merged_unmapped_sibling_import_fails_before_the_reformat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The three-way merge path refuses before the reformat, as the write path does."""
    importer, calls = _reformatting_importer(tmp_path, monkeypatch)
    # Source drifted from the public base, so the file three-way merges.
    (importer.public_base / "m.py").write_text("V = 1\n", encoding="utf-8")
    export = tmp_path / "export"
    export.mkdir()
    (export / "m.py").write_text("V = 1\nW = 2\n", encoding="utf-8")

    with pytest.raises(ImportRequestError, match="imports `dep`"):
        _ = importer._merge_change(change=_UNMAPPED_CHANGE, source_export=export)

    assert calls == []
    assert (importer.destination / "ns/pkg/m.py").read_text(encoding="utf-8") == (
        "from dep import x\nV = 1\nW = 2\n"
    )


def test_a_merged_file_a_reverse_rule_breaks_fails_before_the_reformat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The merge path checks the merged public text, as the write path checks head."""
    importer, calls = _reformatting_importer(tmp_path, monkeypatch)

    # Stands in for a reverse rule that matched inside a longer name.
    def corrupting(
        self: ChangeRequestImporter,
        *,
        public_path: str,
        source_path: str,
        merged_public: bytes,
        ours_public: bytes | None,
    ) -> bytes:
        del self, public_path, source_path, ours_public
        return merged_public.replace(b"through_dep", b"through_ns.dep")

    monkeypatch.setattr(ChangeRequestImporter, "_reverse_changed_lines", corrupting)
    (importer.public_head / "m.py").write_text(
        "def through_dep_x(): ...\nV = 1\n",
        encoding="utf-8",
    )
    (importer.public_base / "m.py").write_text("V = 1\n", encoding="utf-8")
    export = tmp_path / "export"
    export.mkdir()
    (export / "m.py").write_text("V = 1\nW = 2\n", encoding="utf-8")

    with pytest.raises(ImportRequestError, match=r"^reversing m\.py broke"):
        _ = importer._merge_change(change=_UNMAPPED_CHANGE, source_export=export)

    assert calls == []


def test_a_public_base_link_is_read_as_a_link(tmp_path: Path):
    importer = _importer(tmp_path, merge_import=True)
    (importer.public_base / "link").symlink_to("target")

    entry = importer._public_base_entry("link")

    assert entry == import_request.TreeEntry(kind="symlink", data=b"target")


def test_merge_reads_an_identity_symlink_from_the_source(tmp_path: Path):
    """A path the export never ships is the local side as the source holds it."""
    importer = _importer(tmp_path, merge_import=True)
    (importer.source_base / "link").symlink_to("target")

    entry = importer._ours_public_entry(
        public="link",
        source="link",
        source_root=importer.source_base,
        source_export=tmp_path / "public-base",
    )

    assert entry == import_request.TreeEntry(kind="symlink", data=b"target")


def test_merge_skips_a_pyproject_the_source_already_renders(tmp_path: Path):
    importer = _importer(tmp_path, merge_import=True)
    change = ImportChange(public="pyproject.toml", source="d.toml", action="modified")

    resolved, conflicted = importer._merge_pyproject(
        change=change,
        target=importer.destination / "d.toml",
        ours=b"[project]\n",
        head=b"[project]\n",
    )

    assert (resolved.outcome, conflicted) == ("skipped", False)
    assert not (importer.destination / "d.toml").exists()


@pytest.mark.parametrize(
    ("merged", "ours"),
    [(b"\xff\n", b"a\n"), (b"b\n", b"\xff\n")],
    ids=["binary head", "binary base"],
)
def test_reverse_keeps_a_binary_reversal_whole(
    tmp_path: Path,
    merged: bytes,
    ours: bytes,
):
    """Lines cannot be spliced into text that is not UTF-8, so the reversal stands."""
    importer = _importer(tmp_path)
    (importer.source_base / "m.txt").write_text("a\n", encoding="utf-8")

    reversed_data = importer._reverse_changed_lines(
        public_path="m.txt",
        source_path="m.txt",
        merged_public=merged,
        ours_public=ours,
    )

    assert reversed_data == merged


def test_reverse_leaves_a_file_the_source_lacks(tmp_path: Path):
    importer = _importer(tmp_path)

    assert (
        importer._recomment_source_blocks(
            public_path="m.py",
            source_path="m.py",
            transform=_UNCOMMENT,
            content=b"x\n",
        )
        == b"x\n"
    )
    assert (
        importer._reinsert_source_only_regions(
            public_path="m.py",
            source_path="m.py",
            transform=_STRIP_BLOCK,
            content=b"x\n",
            match_path="m.py",
        )
        == b"x\n"
    )


def test_recomment_skips_an_uncomment_block_of_markers_alone(tmp_path: Path):
    importer = _importer(tmp_path)
    (importer.source_base / "m.py").write_text("# S\n# E\nx\n", encoding="utf-8")

    assert (
        importer._recomment_source_blocks(
            public_path="m.py",
            source_path="m.py",
            transform=_UNCOMMENT,
            content=b"x\n",
        )
        == b"x\n"
    )


def test_recomment_rebuilds_an_edited_inline_uncomment(tmp_path: Path):
    importer = _importer(tmp_path)
    (importer.source_base / "m.py").write_text("a\n# b = 1  # S\n", encoding="utf-8")
    inline = replace(_UNCOMMENT, end="")

    assert (
        importer._recomment_source_blocks(
            public_path="m.py",
            source_path="m.py",
            transform=inline,
            content=b"a\nb = 2\n",
        )
        == b"a\n# b = 2  # S\n"
    )


@pytest.mark.parametrize(
    ("source", "public", "message"),
    [
        (
            "a\n# S\nx\n# E\nb\n",
            "a\nb\n# S\n",
            "produced a source tree that cannot be re-exported",
        ),
        ("a\nb\n", "a\n# S\nx\n# E\nb\n", "so its export no longer reproduces"),
    ],
    ids=["a stray start marker", "a block the public edit added"],
)
def test_reinsert_refuses_a_public_edit_that_adds_markers(
    tmp_path: Path,
    source: str,
    public: str,
    message: str,
):
    """Re-export would strip what the contributor wrote, so a human must decide."""
    importer = _importer(tmp_path, transforms=(_STRIP_BLOCK,))
    (importer.source_base / "m.py").write_text(source, encoding="utf-8")

    with pytest.raises(ImportRequestError, match=message):
        importer._reinsert_source_only_regions(
            public_path="m.py",
            source_path="m.py",
            transform=_STRIP_BLOCK,
            content=public.encode(),
            match_path="m.py",
        )


def test_reinsert_refuses_a_line_whose_neighbor_moved_ahead_of_it(tmp_path: Path):
    """The splice lands mid-line, and the follower now precedes every anchor."""
    importer = _importer(tmp_path, transforms=(_INTERNAL_LINES,))
    (importer.source_base / "m.py").write_text(
        "h1\nh2\nnote = 0  # INT\nt1\nt2\n",
        encoding="utf-8",
    )

    with pytest.raises(ImportRequestError, match="cannot place a stripped region"):
        importer._reinsert_source_only_regions(
            public_path="m.py",
            source_path="m.py",
            transform=_INTERNAL_LINES,
            content=b"t1\nlong t2\nh1\nh2\n",
            match_path="m.py",
        )


@pytest.mark.parametrize(
    ("exported", "expected"),
    [({}, False), ({"pyproject.toml": b"[project]\n"}, True)],
    ids=["a missing render", "both renders"],
)
def test_reproduces_compares_the_render_only_when_both_hold_it(
    tmp_path: Path,
    exported: dict[str, bytes],
    expected: bool,
):
    importer = _importer(
        tmp_path,
        files={
            "include": ["**"],
            "pyproject": {"delta": ".export/pyproject.delta.toml"},
        },
    )

    def snapshot(entries: dict[str, bytes]) -> TreeSnapshot:
        return TreeSnapshot(
            entries={
                path: import_request.TreeEntry(kind="file", data=data)
                for path, data in entries.items()
            },
        )

    assert (
        importer._reproduces(
            snapshot(exported),
            snapshot({"pyproject.toml": b"[project]\n"}),
        )
        is expected
    )


def test_exported_until_uncomments_before_a_later_strip():
    """A strip's offsets are into the text every earlier rule left behind."""
    text = import_request._exported_until(
        "# S\n# a = 1\n# E\nb\n",
        transforms=(_UNCOMMENT, _STRIP_BLOCK),
        stop=_STRIP_BLOCK,
        match_path="m.py",
        globstar="one_or_more",
    )

    assert text == "a = 1\nb\n"


def test_forward_replace_applies_regex_groups():
    transform = Transform(
        id="r",
        type="replace",
        path="m.py",
        before="a${n}",
        after="b${n}",
        regex_groups=(("n", "[0-9]"),),
    )

    assert import_request._forward_replace(transform=transform, text="a1 a2 ax") == (
        "b1 b2 ax"
    )


def test_reverse_replace_all_skips_a_rule_that_matches_nothing_wide():
    """A pattern that can match empty text consumes nothing and wins nothing."""
    digits = Transform(
        id="d",
        type="replace",
        path="m.py",
        before="x${g}",
        after="${g}",
        regex_groups=(("g", "[0-9]*"),),
    )
    name = Transform(
        id="n",
        type="replace",
        path="m.py",
        before="loop.pkg",
        after="pkg",
    )

    assert (
        import_request._reverse_replace_all(transforms=(digits, name), text="pkg!")
        == "loop.pkg!"
    )


@pytest.mark.parametrize(
    ("public", "expected"),
    [("a\nX\nY\nc\n", (1, 3)), ("a\nc\n", (1, 1))],
    ids=["rewritten wider", "deleted"],
)
def test_edited_block_bounds_falls_back_to_the_surviving_neighbors(
    public: str,
    expected: tuple[int, int],
):
    bounds = import_request._edited_block_bounds(
        public_text=public,
        whole_export="a\nB\nc\n",
        exported_start=1,
        exported_length=1,
    )

    assert bounds == expected


def test_replace_line_spans_refuses_overlapping_blocks():
    with pytest.raises(ImportRequestError, match="overlapping transformed blocks"):
        import_request._replace_line_spans(
            ["a\n", "b\n", "c\n"],
            replacements=[(0, 2, "x\n"), (1, 3, "y\n")],
        )


@pytest.mark.parametrize(
    ("transform", "edited", "source", "expected"),
    [
        (replace(_UNCOMMENT, end=""), "", "# a  # S\n", "# a  # S\n"),
        (_UNCOMMENT, "a\n\nb\n", "# S\n# a\n# E\n", "# S\n# a\n\n# b\n# E\n"),
    ],
    ids=["a deleted inline line", "a blank line in a block"],
)
def test_recomment_block_keeps_what_has_no_comment_form(
    transform: Transform,
    edited: str,
    source: str,
    expected: str,
):
    assert _recomment_block(edited, source, transform) == expected


def test_three_way_merge_needs_git_on_path(monkeypatch: pytest.MonkeyPatch):
    def no_git(name: str) -> None:
        assert name == "git"

    monkeypatch.setattr(shutil, "which", no_git)

    with pytest.raises(ImportRequestError, match="requires git on PATH"):
        _three_way_merge(current=b"a\n", base=b"a\n", incoming=b"b\n")


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [(b"\xff", b"\xff", True), (b"\xff", b"x", False)],
    ids=["equal bytes", "different bytes"],
)
def test_same_render_compares_bytes_it_cannot_parse(
    left: bytes,
    right: bytes,
    same: bool,
):
    assert import_request._same_render(left, right) is same


def test_text_that_is_not_utf8_is_refused(tmp_path: Path):
    path = tmp_path / "m.txt"
    path.write_bytes(b"\xff\n")

    with pytest.raises(ImportRequestError, match=r"^label$"):
        import_request._read_import_text(path=path, label="label")
    with pytest.raises(
        ImportRequestError,
        match=r"text reversal but is not UTF-8: m\.txt",
    ):
        import_request._decoded(b"\xff\n", public_path="m.txt")


def test_import_result_reports_every_change_under_its_key() -> None:
    result = ImportResult(
        changes=(
            ImportChange(
                public="a.py",
                source="src/a.py",
                action="modified",
                transforms=("rename",),
                outcome="merged",
            ),
        ),
    )

    assert result.to_dict() == {
        "changes": [
            {
                "public": "a.py",
                "source": "src/a.py",
                "action": "modified",
                "transforms": ["rename"],
                "outcome": "merged",
            },
        ],
    }


def test_reversal_reads_the_source_as_utf8(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    importer = _importer(tmp_path)
    (tmp_path / "source-base/m.py").write_text("x = 1\n", encoding="utf-8")
    real = Path.read_text
    reads: list[str | None] = []

    def spy(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        reads.append(encoding)
        return real(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", spy)

    importer._reverse_changed_lines(
        public_path="m.py",
        source_path="m.py",
        merged_public=b"x = 2\n",
        ours_public=b"x = 1\n",
    )

    assert reads == ["utf-8"]


def test_write_symlink_refuses_an_absolute_target(tmp_path: Path):
    (tmp_path / "public").mkdir()
    (tmp_path / "public/link").symlink_to("/etc/hosts")

    with pytest.raises(ImportRequestError, match="Symlink target escapes import tree"):
        import_request._write_symlink(
            public_path=tmp_path / "public/link",
            target=tmp_path / "link",
            public_root=tmp_path / "public",
            destination_root=tmp_path,
        )


def test_rollback_restores_a_replaced_directory(tmp_path: Path):
    (tmp_path / "d").mkdir()
    (tmp_path / "d/f.txt").write_text("kept\n", encoding="utf-8")
    originals = _capture_originals(
        destination=tmp_path,
        changes=(ImportChange(public="d", source="d", action="type_changed"),),
    )
    shutil.rmtree(tmp_path / "d")
    (tmp_path / "d").write_text("file\n", encoding="utf-8")

    import_request._restore_originals(originals)
    import_request._discard_backups(originals)

    assert (tmp_path / "d/f.txt").read_text(encoding="utf-8") == "kept\n"


def _symlinked_destination(tmp_path: Path) -> Path:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to("real")
    return tmp_path / "link"


def _missing_destination(tmp_path: Path) -> Path:
    return tmp_path / "missing"


def _filesystem_root(tmp_path: Path) -> Path:
    del tmp_path
    return Path("/")


@pytest.mark.parametrize(
    ("destination", "message"),
    [
        (_symlinked_destination, "Refusing symlink destination"),
        (_missing_destination, "Import destination must exist"),
        (_filesystem_root, "Refusing dangerous destination"),
    ],
    ids=["a symlink", "missing", "the filesystem root"],
)
def test_import_destination_must_be_a_safe_directory(
    tmp_path: Path,
    destination: Callable[[Path], Path],
    message: str,
):
    with pytest.raises(ImportRequestError, match=message):
        import_request._validate_import_destination(destination(tmp_path))


@pytest.mark.parametrize(
    ("relative", "message"),
    [
        (".", "Import target escapes destination: .$"),
        ("out", "Import target escapes destination: out$"),
        (".git/config", "excluded or unmapped: .git/config"),
        ("../x", r"Import target escapes destination: \.\./x"),
    ],
    ids=["the destination itself", "a link out", "metadata", "a parent"],
)
def test_validated_target_stays_inside_the_destination(
    tmp_path: Path,
    relative: str,
    message: str,
):
    (tmp_path / "out").symlink_to(tmp_path.parent)

    with pytest.raises(ImportRequestError, match=message):
        import_request._validated_target(destination=tmp_path, relative_path=relative)


def test_validated_target_refuses_a_symlink_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Python 3.12, the published floor, raises on a loop where 3.13+ returns."""
    (tmp_path / "loop").symlink_to("loop")
    resolve = Path.resolve

    def resolve_like_312(self: Path, *, strict: bool = False) -> Path:
        if self.name == "loop":
            raise RuntimeError("Symlink loop")
        return resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_like_312)

    with pytest.raises(ImportRequestError, match="cannot be resolved: loop"):
        import_request._validated_target(destination=tmp_path, relative_path="loop")


def _rmtree_that_fails_unless_ignoring_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``shutil.rmtree`` delete, then raise for a caller that keeps its errors."""
    rmtree = shutil.rmtree

    def stuck(path: Path, *, ignore_errors: bool = False, **_: object) -> None:
        rmtree(path, ignore_errors=True)
        if not ignore_errors:
            raise OSError("stuck")

    monkeypatch.setattr(shutil, "rmtree", stuck)


def test_capture_originals_skips_only_paths_under_a_replaced_directory(
    tmp_path: Path,
) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "d/f.txt").write_text("f\n", encoding="utf-8")
    (tmp_path / "other.txt").write_text("o\n", encoding="utf-8")

    originals = _capture_originals(
        destination=tmp_path,
        changes=(
            ImportChange(public="d", source="d", action="type_changed"),
            ImportChange(public="d/f.txt", source="d/f.txt", action="modified"),
            ImportChange(public="other.txt", source="other.txt", action="modified"),
        ),
    )
    import_request._discard_backups(originals)

    assert [original.path for original in originals] == [
        tmp_path / "d",
        tmp_path / "other.txt",
    ]


def test_capture_originals_records_a_shared_absent_parent_once(tmp_path: Path) -> None:
    originals = _capture_originals(
        destination=tmp_path,
        changes=(
            ImportChange(public="a/b/x.txt", source="a/b/x.txt", action="created"),
            ImportChange(public="a/b/y.txt", source="a/b/y.txt", action="created"),
        ),
    )

    assert [(original.path, original.backup) for original in originals] == [
        (tmp_path / "a", None),
    ]


def test_capture_originals_removes_its_backups_without_masking_the_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "good.txt").write_text("good\n", encoding="utf-8")
    (tmp_path / "link").symlink_to(".")
    _rmtree_that_fails_unless_ignoring_errors(monkeypatch)
    changes = (
        ImportChange(public="good.txt", source="good.txt", action="modified"),
        ImportChange(public="bad.txt", source="link/bad.txt", action="created"),
    )

    with pytest.raises(ImportRequestError, match="escapes destination"):
        _capture_originals(destination=tmp_path, changes=changes)


def test_discard_backups_ignores_removal_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "f.txt").write_text("f\n", encoding="utf-8")
    originals = _capture_originals(
        destination=tmp_path,
        changes=(ImportChange(public="f.txt", source="f.txt", action="modified"),),
    )
    backup = originals[0].backup
    assert backup is not None
    _rmtree_that_fails_unless_ignoring_errors(monkeypatch)

    import_request._discard_backups(originals)

    assert not backup.parent.exists()


def test_rollback_keeps_the_symlinks_inside_a_replaced_directory(
    tmp_path: Path,
) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "d/real.txt").write_text("kept\n", encoding="utf-8")
    (tmp_path / "d/dangling").symlink_to("missing.txt")
    originals = _capture_originals(
        destination=tmp_path,
        changes=(ImportChange(public="d", source="d", action="type_changed"),),
    )
    shutil.rmtree(tmp_path / "d")
    (tmp_path / "d").write_text("file\n", encoding="utf-8")

    import_request._restore_originals(originals)
    import_request._discard_backups(originals)

    assert (tmp_path / "d/real.txt").read_text(encoding="utf-8") == "kept\n"
    assert (tmp_path / "d/dangling").readlink() == Path("missing.txt")


def test_rollback_restores_a_replaced_symlink_as_a_link(tmp_path: Path) -> None:
    (tmp_path / "link").symlink_to("missing.txt")
    originals = _capture_originals(
        destination=tmp_path,
        changes=(ImportChange(public="link", source="link", action="modified"),),
    )
    (tmp_path / "link").unlink()
    (tmp_path / "link").write_text("file\n", encoding="utf-8")

    import_request._restore_originals(originals)
    import_request._discard_backups(originals)

    assert (tmp_path / "link").readlink() == Path("missing.txt")


def test_restore_originals_recreates_a_missing_parent_directory(tmp_path: Path) -> None:
    backup = tmp_path / "backup.txt"
    backup.write_text("kept\n", encoding="utf-8")
    original = import_request._OriginalPath(path=tmp_path / "x/y/f.txt", backup=backup)

    import_request._restore_originals((original,))

    assert (tmp_path / "x/y/f.txt").read_text(encoding="utf-8") == "kept\n"


def test_restore_originals_restores_every_path_around_a_created_one(
    tmp_path: Path,
) -> None:
    (tmp_path / "keep.txt").write_text("old\n", encoding="utf-8")
    originals = _capture_originals(
        destination=tmp_path,
        changes=(
            ImportChange(public="keep.txt", source="keep.txt", action="modified"),
            ImportChange(public="new/f.txt", source="new/f.txt", action="created"),
        ),
    )
    (tmp_path / "keep.txt").write_text("changed\n", encoding="utf-8")
    (tmp_path / "new").mkdir()
    (tmp_path / "new/f.txt").write_text("new\n", encoding="utf-8")

    import_request._restore_originals(originals)
    import_request._discard_backups(originals)

    assert (tmp_path / "keep.txt").read_text(encoding="utf-8") == "old\n"
    assert not (tmp_path / "new").exists()


def test_highest_absent_path_names_the_first_missing_ancestor(tmp_path: Path) -> None:
    (tmp_path / "kept").mkdir()

    assert import_request._highest_absent_path(
        destination=tmp_path,
        target=tmp_path / "x/y/f.txt",
    ) == (tmp_path / "x")
    assert import_request._highest_absent_path(
        destination=tmp_path,
        target=tmp_path / "kept/new/f.txt",
    ) == (tmp_path / "kept/new")


def test_entry_parents_are_the_strict_directory_prefixes() -> None:
    entries = {"a/b/c.txt": _file(b""), "top.txt": _file(b"")}

    assert import_request._entry_parent_paths(entries) == {"a", "a/b"}
    assert import_request._has_parent("a/b/c", parents={"a"})
    assert not import_request._has_parent("a/b", parents={"a/b"})
    assert not import_request._has_parent("a/b", parents={"."})


@pytest.mark.parametrize(
    ("path", "metadata"),
    [
        (".copybarista", True),
        (".copybarista/state", True),
        ("pkg/.git/config", True),
        (".copybaristax/state", False),
        ("pkg/module.py", False),
    ],
)
def test_metadata_paths_are_vcs_and_copybarista_state(
    path: str,
    *,
    metadata: bool,
) -> None:
    assert import_request._is_metadata_path(path) is metadata


@pytest.mark.parametrize(
    ("mode", "executable"),
    [(0o600, False), (0o700, True), (0o610, True), (0o601, True)],
)
def test_a_file_is_executable_when_any_execute_bit_is_set(
    tmp_path: Path,
    mode: int,
    *,
    executable: bool,
) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"x")
    path.chmod(mode)

    assert import_request._tree_file(path).executable is executable


def test_tree_snapshot_diff_reports_a_directory_replaced_by_a_file() -> None:
    directory = TreeSnapshot(entries={"d/f.txt": _file(b"1"), "e.txt": _file(b"1")})
    file = TreeSnapshot(entries={"d": _file(b"2"), "e.txt": _file(b"2")})

    assert [(c.path, c.action) for c in directory.diff(file).changes] == [
        ("d", "type_changed"),
        ("e.txt", "modified"),
    ]
    assert [(c.path, c.action) for c in file.diff(directory).changes] == [
        ("d", "type_changed"),
        ("d/f.txt", "created"),
        ("e.txt", "modified"),
    ]


def test_tree_snapshot_keeps_a_symlinked_directory_after_a_metadata_one(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_text("ref\n", encoding="utf-8")
    (tmp_path / "target").mkdir()
    (tmp_path / "zlink").symlink_to("target")

    entries = TreeSnapshot.from_root(tmp_path).entries

    assert entries["zlink"] == TreeEntry(kind="symlink", data=b"target")
    assert ".git/HEAD" not in entries


def test_match_count_counts_through_the_template_each_flavour_compiles() -> None:
    regex = Transform(
        id="r",
        type="replace",
        path="m.py",
        before="a${n}",
        after="b${n}",
        regex_groups=(("n", "[0-9]"),),
    )
    module = Transform(
        id="m",
        type="replace",
        path="m.py",
        before="x.pkg",
        after="pkg",
        module=True,
    )

    assert import_request._match_count(regex, "a${n}", "a1 a2 ax") == 2
    assert import_request._match_count(module, "x.pkg", "import x.pkg\nx.pkg_y\n") == 1
    assert import_request._match_count(_rule("a", "b"), "a", "a a") == 2


def test_forward_replace_applies_a_module_rename_in_every_spelling() -> None:
    transform = Transform(
        id="m",
        type="replace",
        path="m.py",
        before="loop.pkg.mod",
        after="pkg.mod",
        module=True,
    )

    assert import_request._forward_replace(
        transform=transform,
        text="import loop.pkg.mod\nfrom loop.pkg import mod\n",
    ) == ("import pkg.mod\nfrom pkg import mod\n")


def test_reverse_replace_all_renders_each_rules_own_template() -> None:
    digits = Transform(
        id="d",
        type="replace",
        path="m.py",
        before="x${g}",
        after="${g}",
        regex_groups=(("g", "[0-9]+"),),
    )
    module = Transform(
        id="m",
        type="replace",
        path="m.py",
        before="loop.pkg.mod",
        after="pkg.mod",
        module=True,
    )

    assert import_request._reverse_replace_all(
        transforms=(digits, module, _rule("alpha", "AA")),
        text="pkg 7\nimport pkg.mod\nfrom pkg import mod\nAA\n",
    ) == ("pkg x7\nimport loop.pkg.mod\nfrom loop.pkg import mod\nalpha\n")


@pytest.mark.parametrize(
    ("rules", "text", "reversed_text"),
    [
        ((("x", "P"), ("y", "PQ")), "PQ", "y"),
        ((("y", "PQ"), ("x", "P")), "PQ", "y"),
        ((("x", "PP"), ("y", "PP")), "PP", "x"),
    ],
    ids=["longer-later", "longer-first", "tie-keeps-earlier"],
)
def test_reverse_replace_all_takes_the_longest_match_then_the_earlier_rule(
    rules: tuple[tuple[str, str], ...],
    text: str,
    reversed_text: str,
) -> None:
    assert (
        import_request._reverse_replace_all(
            transforms=tuple(_rule(before, after) for before, after in rules),
            text=text,
        )
        == reversed_text
    )


@pytest.mark.parametrize(
    ("globstar", "exported"),
    [("zero_or_more", "AA\n"), ("one_or_more", "alpha\n")],
)
def test_exported_until_skips_what_export_did_not_apply_to_the_text(
    globstar: Globstar,
    exported: str,
) -> None:
    transforms = (
        Transform(id="mv", type="move", path="m.py", destination="n.py"),
        Transform(id="rf", type="ruff_format", path="m.py"),
        _rule("alpha", "zzz", path="other.py"),
        _rule("alpha", "AA", path="**/*.py"),
        _STRIP,
    )

    assert (
        import_request._exported_until(
            "alpha\n",
            transforms=transforms,
            stop=_STRIP,
            match_path="m.py",
            globstar=globstar,
        )
        == exported
    )


@pytest.mark.parametrize(
    ("reverse_before", "reverse_after", "explicit"),
    [("a", "", True), ("", "b", True), ("a", "b", True), ("", "", False)],
)
def test_a_reversal_is_explicit_when_either_side_is_given(
    reverse_before: str,
    reverse_after: str,
    *,
    explicit: bool,
) -> None:
    transform = Transform(
        id="r",
        type="replace",
        path="m.py",
        before="x",
        after="y",
        reverse_before=reverse_before,
        reverse_after=reverse_after,
    )

    assert import_request._has_explicit_reversal(transform) is explicit


@pytest.mark.parametrize(
    ("exported", "source", "same"),
    [
        (["f(\n", "a,\n", ")\n"], ["f(a)\n"], True),
        (["a\n", "b\n"], ["a b\n"], True),
        (["Xa\n"], ["a\n"], False),
        (["a\n"], ["b\n"], False),
    ],
    ids=["rewrapped", "joined", "extra-letter", "different-token"],
)
def test_same_tokens_ignores_only_wrapping(
    exported: list[str],
    source: list[str],
    *,
    same: bool,
) -> None:
    assert import_request._same_tokens(exported, source=source) is same


def _merge_file_returning(
    returncode: int,
    *,
    stdout: bytes = b"",
    stderr: bytes = b"",
) -> Callable[..., CompletedProcess[bytes]]:
    """Return a ``subprocess.run`` stand-in whose ``git merge-file`` exits so."""
    return functools.partial(
        _merge_file_process,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


# ``check`` has no default, unlike ``subprocess.run``'s: the merge reads git's exit code
# itself, so a call that omits or sets it fails here rather than passing by luck.
def _merge_file_process(
    argv: list[str],
    *,
    check: bool,
    returncode: int,
    stdout: bytes,
    stderr: bytes,
    **_: object,
) -> CompletedProcess[bytes]:
    """Answer one ``git merge-file`` run, raising as ``check`` makes it."""
    done = CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)
    if check:
        done.check_returncode()
    return done


@pytest.mark.parametrize(
    ("returncode", "conflicted"),
    [(0, False), (1, True), (127, True)],
)
def test_three_way_merge_reports_the_conflicts_git_counts(
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    *,
    conflicted: bool,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        _merge_file_returning(returncode, stdout=b"merged\n"),
    )

    assert _three_way_merge(current=b"", base=b"", incoming=b"") == (
        b"merged\n",
        conflicted,
    )


@pytest.mark.parametrize(
    ("incoming", "marker_size"),
    [(b"a\n", 7), (b"12345678\n", 9)],
    ids=["diff3 width", "past the longest line"],
)
def test_three_way_merge_runs_git_with_named_scratch_and_wide_markers(
    monkeypatch: pytest.MonkeyPatch,
    incoming: bytes,
    marker_size: int,
) -> None:
    """Git merges in a named scratch directory with markers no input line matches.

    Markers are diff3's 7 characters, or one longer than the longest line.
    """
    argvs: list[list[str]] = []
    merge_file = _merge_file_returning(0)

    def run(argv: list[str], **kwargs: object) -> CompletedProcess[bytes]:
        argvs.append(argv)
        return merge_file(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    _three_way_merge(current=b"", base=b"", incoming=incoming)

    assert f"--marker-size={marker_size}" in argvs[0]
    assert Path(argvs[0][-1]).parent.name.startswith("copybarista-merge-")


def test_three_way_merge_raises_when_git_exits_with_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        _merge_file_returning(128, stderr=b"bad \xff"),
    )

    with pytest.raises(ImportRequestError, match="exited 128: bad \ufffd"):
        _three_way_merge(current=b"", base=b"", incoming=b"")


def test_import_text_is_read_as_utf8(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "m.txt").write_text("x\n", encoding="utf-8")
    real = Path.read_text
    reads: list[str | None] = []

    def spy(self: Path, encoding: str | None = None, errors: str | None = None) -> str:
        reads.append(encoding)
        return real(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", spy)

    text = import_request._read_import_text(path=tmp_path / "m.txt", label="label")

    assert (text, reads) == ("x\n", ["utf-8"])


@pytest.mark.parametrize("relative", ["/etc/hosts", "a/../b"])
def test_relative_target_refuses_an_absolute_or_a_parent_path(
    tmp_path: Path,
    relative: str,
) -> None:
    with pytest.raises(ImportRequestError, match="Import target escapes destination"):
        import_request._relative_target(destination=tmp_path, relative_path=relative)


def test_import_destination_refuses_the_home_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    with pytest.raises(ImportRequestError, match="Refusing dangerous destination"):
        import_request._validate_import_destination(tmp_path)


def test_write_symlink_creates_the_missing_parent_directories(tmp_path: Path) -> None:
    (tmp_path / "public").mkdir()
    (tmp_path / "public/link").symlink_to("target.txt")
    destination = tmp_path / "destination"
    destination.mkdir()

    import_request._write_symlink(
        public_path=tmp_path / "public/link",
        target=destination / "a/b/link",
        public_root=tmp_path / "public",
        destination_root=destination,
    )

    assert (destination / "a/b/link").readlink() == Path("target.txt")


def test_replace_line_spans_takes_adjacent_spans_but_not_one_past_the_end() -> None:
    lines = ["a\n", "b\n"]

    assert (
        import_request._replace_line_spans(
            lines,
            replacements=[(0, 1, "x\n"), (1, 2, "y\n")],
        )
        == "x\ny\n"
    )
    with pytest.raises(ImportRequestError, match="overlapping transformed blocks"):
        import_request._replace_line_spans(lines, replacements=[(0, 4, "x\n")])


@pytest.mark.parametrize(
    ("kept_to_public", "before_index", "after_index", "expected"),
    [
        ([3, 4], -1, 0, 3),
        ([5, 7], 0, 1, 6),
        ([None, 7], 0, 1, 7),
        ([5, None], 0, 1, 99),
    ],
    ids=["first-run", "after-aligned-line", "rewritten-before", "trailing"],
)
def test_placement_index_lands_a_run_by_its_aligned_neighbours(
    kept_to_public: list[int | None],
    before_index: int,
    after_index: int,
    expected: int,
) -> None:
    assert (
        import_request._placement_index(
            kept_to_public=kept_to_public,
            before_index=before_index,
            after_index=after_index,
            public_line_count=99,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("whole_export", "public", "start", "length", "expected"),
    [
        ("a\nB1\nB2\nB3\nc\n", "a\nX1\nX2\nX3\nc\n", 2, 1, (2, 3)),
        ("a\nB\nC\nd\n", "a\nX\nC\nd\n", 1, 2, (1, 3)),
        ("x\nB\nC\nd\n", "y\nB\nZ\nd\n", 1, 2, (0, 3)),
        ("a\nB\nC\nd\n", "a\nX\nC\ne\n", 1, 2, (1, 4)),
        ("B\nc\n", "X\nY\nc\n", 0, 1, (0, 2)),
        ("a\nB\n", "a\nX\nY\n", 1, 1, (1, 3)),
        ("x\nu\n", "u\n" + "x\n" * 199, 0, 1, (1, 2)),
    ],
    ids=[
        "same-width-rewrite-inside-a-run",
        "block-half-kept",
        "rewrite-ends-where-the-block-starts",
        "rewrite-starts-where-the-block-ends",
        "block-at-the-top",
        "block-at-the-bottom",
        "many-identical-lines",
    ],
)
def test_edited_block_bounds_follow_the_aligned_lines(
    whole_export: str,
    public: str,
    start: int,
    length: int,
    expected: tuple[int, int],
) -> None:
    bounds = import_request._edited_block_bounds(
        public_text=public,
        whole_export=whole_export,
        exported_start=start,
        exported_length=length,
    )

    assert bounds == expected


def test_edited_block_bounds_refuses_a_block_cut_by_a_rewrite() -> None:
    with pytest.raises(ImportRequestError, match="positional boundary"):
        import_request._edited_block_bounds(
            public_text="a\nX\nd\n",
            whole_export="a\nB\nC\nd\n",
            exported_start=1,
            exported_length=1,
        )


def test_kept_lines_align_even_among_many_identical_ones() -> None:
    aligned = import_request._align_kept_to_public(
        ["x\n", "u\n"],
        ["u\n", *["x\n"] * 199],
    )

    assert aligned == [1, None]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("a\n# S\ni\n# E\n", [("# S\ni\n# E\n", 1)]),
        ("# S\n# E\nx\n", [("# S\n# E\n", 0)]),
        (
            "a\n# S\ni\n# E\n# S\nj\n# E\nb\n",
            [("# S\ni\n# E\n", 1), ("# S\nj\n# E\n", 2)],
        ),
        ("# S\nx\n", []),
    ],
    ids=["one", "start-at-the-top-and-empty", "adjacent", "unterminated"],
)
def test_uncomment_source_blocks_locate_each_block_and_its_export_position(
    source: str,
    expected: list[tuple[str, int]],
) -> None:
    blocks = import_request._uncomment_source_blocks(source, _UNCOMMENT)

    assert [(block.text, block.exported_start) for block in blocks] == expected


def test_uncomment_source_blocks_locate_each_inline_marker() -> None:
    inline = replace(_UNCOMMENT, end="")

    blocks = import_request._uncomment_source_blocks(
        "a\n# b = 1  # S\nc\n# d = 2  # S\n",
        inline,
    )

    assert [(block.text, block.exported_start) for block in blocks] == [
        ("# b = 1  # S\n", 1),
        ("# d = 2  # S\n", 3),
    ]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("# IF\n# ENDIF\nx\n", [("# IF\n# ENDIF\n", 0)]),
        (
            "a\n# IF\ni\n# ELSE\n# p\n# ENDIF\nb\n# IF\nj\n# ELSE\n# q\n# ENDIF\n",
            [
                ("# IF\ni\n# ELSE\n# p\n# ENDIF\n", 1),
                ("# IF\nj\n# ELSE\n# q\n# ENDIF\n", 3),
            ],
        ),
        ("# IF\nx\n", []),
    ],
    ids=["empty", "two", "unterminated"],
)
def test_else_source_blocks_locate_each_block_and_its_export_position(
    source: str,
    expected: list[tuple[str, int]],
) -> None:
    transform = Transform(
        id="e",
        type="strip_block",
        path="m.py",
        start="# IF",
        end="# ENDIF",
        else_marker="# ELSE",
    )

    blocks = import_request._else_source_blocks(source, transform)

    assert [(block.text, block.exported_start) for block in blocks] == expected


def test_reverse_transform_ids_lists_only_the_reversible_content_rules(
    tmp_path: Path,
) -> None:
    importer = _importer(
        tmp_path,
        transforms=(
            _rule("a", "A"),
            Transform(id="il", type="internal_lines", path="m.py", start="# INT"),
            _STRIP_BLOCK,
            Transform(id="rf", type="ruff_format", path="m.py"),
            Transform(id="mv", type="move", path="m.py", destination="n.py"),
            _rule("b", "B"),
            _rule("c", "C", path="other.py"),
            Transform(
                id="other",
                type="replace",
                path="m.py",
                before="d",
                after="D",
                reversible=False,
            ),
        ),
    )

    assert importer._reverse_transform_ids("m.py") == ("b>B", "a>A")


@pytest.mark.parametrize(
    ("globstar", "ids"),
    [("zero_or_more", ("a>A",)), ("one_or_more", ())],
)
def test_reverse_transform_ids_match_under_the_workflow_globstar(
    tmp_path: Path,
    globstar: Globstar,
    ids: tuple[str, ...],
) -> None:
    importer = _importer(tmp_path, transforms=(_rule("a", "A", path="**/*.py"),))
    importer = replace(importer, config=replace(importer.config, globstar=globstar))

    assert importer._reverse_transform_ids("m.py") == ids


@pytest.mark.parametrize("missing", ["public-base", "public-head"])
def test_plan_names_the_snapshot_root_that_is_missing(
    tmp_path: Path,
    missing: str,
) -> None:
    importer = _importer(tmp_path)
    shutil.rmtree(tmp_path / missing)
    label = "Public base" if missing == "public-base" else "Public head"

    with pytest.raises(ImportRequestError, match=f"^{label} root must be an existing"):
        importer.plan()


def test_plan_lists_the_reversible_transforms_of_each_change(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    config = load_config(paths.config)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    importer = ChangeRequestImporter(
        config=config,
        public_base=paths.public_base,
        public_head=public_head,
        source_base=paths.source_base,
        destination=_copy_tree(paths.source_base, tmp_path / "destination"),
    )

    changes = importer.plan().changes

    assert [(change.public, change.transforms) for change in changes] == [
        ("pkg/module.py", (config.transforms[0].id,)),
    ]


def test_plan_keeps_going_after_a_relocated_deletion(tmp_path: Path) -> None:
    paths = _relocated_fixture(tmp_path)
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    shutil.rmtree(public_head / "typings")
    (public_head / "zzz.txt").write_text("z\n", encoding="utf-8")
    importer = ChangeRequestImporter(
        config=load_config(paths.config),
        public_base=paths.public_base,
        public_head=public_head,
        source_base=paths.source_base,
        destination=_copy_tree(paths.source_base, tmp_path / "destination"),
        merge_import=True,
    )

    assert [change.public for change in importer.plan().changes] == ["zzz.txt"]


def test_path_mapper_selects_files_under_the_workflow_globstar() -> None:
    config = parse_config(
        {"workflow": {"source_root": ""}, "files": {"include": ["**/*.py"]}},
    )

    mapper = PathMapper(config=replace(config, globstar="zero_or_more"))
    assert mapper.source_path("m.py") == "m.py"
    mapper = PathMapper(config=replace(config, globstar="one_or_more"))
    with pytest.raises(ImportRequestError, match="excluded or unmapped"):
        mapper.source_path("m.py")


def test_path_mapper_filters_a_copy_under_the_workflow_globstar() -> None:
    config = parse_config(
        {
            "workflow": {"source_root": ""},
            "files": {
                "include": ["**"],
                "copy": [
                    {"source": "lib", "destination": "pub", "include": ["**/*.py"]},
                ],
            },
        },
    )
    mapper = PathMapper(config=replace(config, globstar="zero_or_more"))
    assert mapper.source_path("pub/x.py") == "lib/x.py"
    mapper = PathMapper(config=replace(config, globstar="one_or_more"))
    with pytest.raises(ImportRequestError, match="excluded or unmapped"):
        mapper.source_path("pub/x.py")


def test_copied_source_path_takes_a_dot_slash_destination_as_the_root() -> None:
    config = parse_config(
        {"workflow": {"source_root": ""}, "files": {"include": ["**"]}},
    )
    copy = FileCopy(source="lib", destination="./")
    mapper = PathMapper(
        config=replace(config, files=replace(config.files, copy=(copy,))),
    )

    assert mapper._copied_source_path("x.md", root_destination=True) == (
        "lib/x.md",
        True,
    )


@pytest.mark.parametrize(
    ("copies", "public", "root", "expected"),
    [
        (
            [{"source": "lib", "destination": "pub"}],
            "pub/x.py",
            False,
            ("lib/x.py", True),
        ),
        (
            [{"source": "lib/f.py", "destination": "pub/f.py"}],
            "pub/f.py",
            False,
            ("lib/f.py", True),
        ),
        ([{"source": "lib", "destination": "."}], "x.md", True, ("lib/x.md", True)),
        ([{"source": "lib", "destination": "pub"}], "other/x.py", False, ("", False)),
        (
            [{"source": "lib", "destination": "pub", "include": ["*.txt"]}],
            "pub/x.py",
            False,
            ("", True),
        ),
        (
            [
                {"source": "a/f.py", "destination": "pub/f.py", "include": ["*.txt"]},
                {"source": "b", "destination": "pub"},
            ],
            "pub/f.py",
            False,
            ("b/f.py", True),
        ),
        (
            [
                {"source": "r1", "destination": ".", "include": ["*.txt"]},
                {"source": "r2", "destination": "."},
            ],
            "x.md",
            True,
            ("r2/x.md", True),
        ),
    ],
    ids=[
        "subtree",
        "file",
        "root-dot",
        "uncovered",
        "filtered-out",
        "filtered-file-then-subtree",
        "filtered-root-then-root",
    ],
)
def test_copied_source_path_reports_the_copy_that_owns_the_path(
    copies: list[dict[str, object]],
    public: str,
    *,
    root: bool,
    expected: tuple[str, bool],
) -> None:
    mapper = PathMapper(
        config=parse_config(
            {
                "workflow": {"source_root": ""},
                "files": {"include": ["**"], "copy": copies},
            },
        ),
    )

    assert mapper._copied_source_path(public, root_destination=root) == expected


@pytest.mark.parametrize(
    ("moves", "relocated"),
    [
        ([{"path": "", "destination": "pub"}], "shared/stubs/x.pyi"),
        (
            [
                {"path": "", "destination": "pub"},
                {"path": "stubs", "destination": "pub/stubs"},
            ],
            "",
        ),
    ],
    ids=["whole-tree-move", "back-move-ships-it"],
)
def test_relocation_yields_only_to_a_move_that_still_ships_the_tree(
    moves: list[dict[str, str]],
    relocated: str,
) -> None:
    config = parse_config(
        {
            "workflow": {"source_root": ""},
            "files": {
                "include": ["**"],
                "moves": moves,
                "relocated": [{"public": "pub/stubs", "source": "shared/stubs"}],
            },
        },
    )

    assert PathMapper(config=config).relocated_source_path("pub/stubs/x.pyi") == (
        relocated
    )


def test_path_mapper_maps_ordinary_paths_beside_a_rendered_pyproject() -> None:
    config = parse_config(
        {
            "workflow": {"source_root": ""},
            "files": {
                "include": ["**"],
                "pyproject": {"delta": ".export/pyproject.delta.toml"},
            },
        },
    )

    assert PathMapper(config=config).source_path("m.py") == "m.py"


def test_merge_import_lists_every_conflicting_path_in_order(tmp_path: Path) -> None:
    source_base = tmp_path / "source-base"
    public_base = tmp_path / "public-base"
    public_head = tmp_path / "public-head"
    for root, text in (
        (source_base, "LOCAL\n"),
        (public_base, "base\n"),
        (public_head, "head\n"),
    ):
        root.mkdir()
        for name in ("b.txt", "a.txt"):
            (root / name).write_text(text, encoding="utf-8")

    with pytest.raises(
        ImportRequestError,
        match=r"^Merge import produced conflicts in: a\.txt, b\.txt$",
    ):
        _merge_import(
            tmp_path,
            source_base=source_base,
            public_base=public_base,
            public_head=public_head,
        )


def test_import_change_request_passes_verify_through(tmp_path: Path) -> None:
    paths = _fixture(tmp_path)
    (paths.source_base / "internal/demo/pkg/module.py").write_text(
        "from internal.demo import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )
    public_head = _copy_tree(paths.public_base, tmp_path / "public-head")
    (public_head / "pkg/module.py").write_text(
        "from copybarista.public import api\nVALUE = 'head'\n",
        encoding="utf-8",
    )

    result = import_change_request(
        ImportRequest(
            config=load_config(paths.config),
            public_base=paths.public_base,
            public_head=public_head,
            source_base=paths.source_base,
            destination=_copy_tree(paths.source_base, tmp_path / "destination"),
            verify=False,
        ),
    )

    assert [change.public for change in result.changes] == ["pkg/module.py"]


def test_public_base_bytes_are_empty_for_a_missing_path_and_for_a_link(
    tmp_path: Path,
) -> None:
    importer = _importer(tmp_path)
    (importer.public_base / "f.txt").write_bytes(b"data")
    (importer.public_base / "link").symlink_to("f.txt")

    assert importer._public_base_bytes("f.txt") == b"data"
    assert importer._public_base_bytes("missing") == b""
    assert importer._public_base_bytes("link") == b""


@pytest.mark.parametrize(
    ("before", "source"),
    [("a.b.pub", "from a.b.pub import x\n"), ("pub.pub", "pub.pub\n")],
    ids=["one-occurrence", "two-occurrences"],
)
def test_check_injective_reverse_accepts_source_text_a_before_explains(
    tmp_path: Path,
    before: str,
    source: str,
) -> None:
    importer = _importer(tmp_path)
    (importer.source_base / "m.py").write_text(source, encoding="utf-8")

    importer._check_injective_reverse(
        public_path="m.py",
        source_path="m.py",
        transform=_rule(before, "pub"),
        text="x\n",
    )


def test_check_injective_reverse_rejects_exported_text_in_a_new_public_file(
    tmp_path: Path,
) -> None:
    importer = _importer(tmp_path)

    with pytest.raises(ImportRequestError, match="adds exported replacement text"):
        importer._check_injective_reverse(
            public_path="n.py",
            source_path="n.py",
            transform=_rule("a.b.pub", "pub"),
            text="pub\n",
        )


@pytest.mark.parametrize(
    ("side", "message"),
    [
        ("source_base", r"^Source base path is not UTF-8: .*m\.py$"),
        ("public_base", r"^Public base path is not UTF-8: m\.py$"),
    ],
)
def test_check_injective_reverse_names_the_base_that_is_not_utf8(
    tmp_path: Path,
    side: str,
    message: str,
) -> None:
    importer = _importer(tmp_path)
    (tmp_path / side.replace("_", "-") / "m.py").write_bytes(b"\xff\n")

    with pytest.raises(ImportRequestError, match=message):
        importer._check_injective_reverse(
            public_path="m.py",
            source_path="m.py",
            transform=_rule("a.b.pub", "pub"),
            text="x\n",
        )


def test_check_injective_reverses_checks_the_rules_the_workflow_globstar_matches(
    tmp_path: Path,
) -> None:
    importer = _importer(tmp_path, transforms=(_rule("a.b.pub", "pub", "**/*.py"),))
    narrow = replace(importer, config=replace(importer.config, globstar="one_or_more"))
    importer = replace(
        importer,
        config=replace(importer.config, globstar="zero_or_more"),
    )

    narrow._check_injective_reverses(
        public_path="m.py",
        source_path="m.py",
        data=b"pub\n",
    )
    with pytest.raises(ImportRequestError, match="adds exported replacement text"):
        importer._check_injective_reverses(
            public_path="m.py",
            source_path="m.py",
            data=b"pub\n",
        )
    with pytest.raises(ImportRequestError, match=r"not UTF-8: m\.py$"):
        importer._check_injective_reverses(
            public_path="m.py",
            source_path="m.py",
            data=b"\xff\n",
        )


def test_recomment_names_a_source_that_is_not_utf8(tmp_path: Path) -> None:
    importer = _importer(tmp_path)
    (importer.source_base / "m.py").write_bytes(b"\xff\n")

    with pytest.raises(ImportRequestError, match=r"^Source base path is not UTF-8: "):
        importer._recomment_source_blocks(
            public_path="m.py",
            source_path="m.py",
            transform=_UNCOMMENT,
            content=b"x\n",
        )
    with pytest.raises(ImportRequestError, match=r"^Source base path is not UTF-8: "):
        importer._reinsert_source_only_regions(
            public_path="m.py",
            source_path="m.py",
            transform=_STRIP_BLOCK,
            content=b"x\n",
            match_path="m.py",
        )


def test_recomment_restores_the_block_after_one_that_exports_nothing(
    tmp_path: Path,
) -> None:
    importer = _importer(tmp_path)
    (importer.source_base / "m.py").write_text(
        "# S\n# E\n# S\n# a\n# E\n",
        encoding="utf-8",
    )

    assert (
        importer._recomment_source_blocks(
            public_path="m.py",
            source_path="m.py",
            transform=_UNCOMMENT,
            content=b"a\n",
        )
        == b"# S\n# a\n# E\n"
    )


def test_recomment_keeps_an_unedited_block_byte_for_byte(tmp_path: Path) -> None:
    importer = _importer(tmp_path)
    source = "# S\n#a = 1\n#b = 2\n# E\n"
    (importer.source_base / "m.py").write_text(source, encoding="utf-8")

    assert (
        importer._recomment_source_blocks(
            public_path="m.py",
            source_path="m.py",
            transform=_UNCOMMENT,
            content=b"a = 1\nb = 2\n",
        )
        == source.encode()
    )


@pytest.mark.parametrize(
    ("globstar", "rebuilt"),
    [
        ("zero_or_more", b"A = x\nnote = 0  # INT\nB = 3\n"),
        ("one_or_more", b"A = x\nB = 3\nnote = 0  # INT\n"),
    ],
)
def test_reinsertion_offsets_follow_the_rules_the_workflow_globstar_matches(
    tmp_path: Path,
    globstar: Globstar,
    rebuilt: bytes,
) -> None:
    importer = _importer(
        tmp_path,
        transforms=(_rule("SRCNAME", "x", path="**/*.py"), _INTERNAL_LINES),
    )
    importer = replace(importer, config=replace(importer.config, globstar=globstar))
    (importer.source_base / "m.py").write_text(
        "A = SRCNAME\nnote = 0  # INT\nB = 2\n",
        encoding="utf-8",
    )

    assert (
        importer._reinsert_source_only_regions(
            public_path="m.py",
            source_path="m.py",
            transform=_INTERNAL_LINES,
            content=b"A = x\nB = 3\n",
            match_path="m.py",
        )
        == rebuilt
    )


def test_a_conflicting_pyproject_edit_is_reported_as_a_merged_conflict(
    tmp_path: Path,
) -> None:
    source_base, config, public_base = _pyproject_drift_fixture(
        tmp_path,
        drift="b = 4\nc = 1\n",
    )
    public_head = _copy_tree(public_base, tmp_path / "public-head")
    (public_head / "pyproject.toml").write_text("b = 3\nc = 1\n", encoding="utf-8")
    loaded = load_config(config)
    source_export = tmp_path / "source-export"
    export_folder(config=loaded, source_ref=source_base, destination=source_export)
    importer = ChangeRequestImporter(
        config=loaded,
        public_base=public_base,
        public_head=public_head,
        source_base=source_base,
        destination=_copy_tree(source_base, tmp_path / "destination"),
        merge_import=True,
    )
    change = ImportChange(
        public="pyproject.toml",
        source="internal/demo/pyproject.delta.toml",
        action="modified",
    )

    resolved, conflicted = importer._merge_change(
        change=change,
        source_export=source_export,
    )

    assert (resolved.outcome, conflicted) == ("merged", True)


if __name__ == "__main__":
    from copybarista.lib.testing.runner import test_main

    test_main(__file__)
