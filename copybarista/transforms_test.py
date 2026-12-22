"""Tests for Copybarista text transforms."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from subprocess import CompletedProcess
from threading import Barrier
from typing import TYPE_CHECKING, override

import fcntl
import os
import shutil
import subprocess
import sys

import pytest

from copybarista import transforms
from copybarista.commands import CommandResult, CommandRunner
from copybarista.config import Transform
from copybarista.errors import ExportError, TransformError
from copybarista.lib.userdirs import cache_dir
from copybarista.manifest import ManifestEntry, TransformFileReport, TransformReport
from copybarista.transforms import (
    apply_transforms,
    biome_format,
    strip_source_regions,
    strip_source_text,
    uncomment_source_text,
)


if TYPE_CHECKING:
    from pathlib import Path
    from typing import TextIO

    from copybarista.globs import Globstar


@pytest.mark.parametrize(
    ("transform", "source"),
    [
        (
            Transform(id="x", type="strip_block", path="m", start="# S", end="# E"),
            "keep a\n# S\nsecret\n# E\nkeep b\n",
        ),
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
        ),
        (
            Transform(id="x", type="strip_block", path="m", start="# S", end="# E"),
            "prefix # S\nsecret\n# E\nkeep\n",
        ),
        (
            Transform(id="x", type="strip_block", path="m", start="# S", end="# E"),
            "a\n# S\nx\n# E\n\n\nb\n",
        ),
        (
            Transform(id="x", type="strip_block", path="m", start="# S", end="# E"),
            "# S\nx\n# E\n# S\ny\n# E\n",
        ),
        (
            Transform(id="x", type="internal_lines", path="m", start="# INT"),
            "import a\nimport secret  # INT\nVALUE = 1\n",
        ),
    ],
)
def test_strip_source_regions_matches_export_and_reconstructs(
    transform: Transform,
    source: str,
):
    """The region oracle agrees with the export and reconstructs the source.

    ``strip_source_regions`` must return exactly the exported text
    ``strip_source_text`` produces, and re-inserting its reported regions into
    that exported text (right to left) must rebuild the original source byte for
    byte. This is the invariant the reverse-import re-insertion relies on.
    """
    stripped, regions = strip_source_regions(source, transform)
    assert stripped == strip_source_text(source, transform)
    rebuilt = stripped
    for offset, text in reversed(regions):
        rebuilt = rebuilt[:offset] + text + rebuilt[offset:]
    assert rebuilt == source


def test_required_replace_changes_all_literal_matches(tmp_path: Path):
    path = tmp_path / "module_test.py"
    path.write_text("from old import A\nfrom old import B\n", encoding="utf-8")

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="replace-import",
                type="replace",
                path="module_test.py",
                before="from old import",
                after="from new import",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == (
        "from new import A\nfrom new import B\n"
    )
    assert result.changed == 1
    assert result.count == 2
    assert [(file.source, file.destination, file.count) for file in result.files] == [
        ("module_test.py", "module_test.py", 2),
    ]


def test_replace_reports_total_occurrences_and_source_mapping(tmp_path: Path):
    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    first.write_text("old old\n", encoding="utf-8")
    second.write_text("old\n", encoding="utf-8")

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="replace-token",
                type="replace",
                path="*.py",
                before="old",
                after="new",
            ),
        ),
        files=(
            _entry(source="project/first.py", destination="first.py"),
            _entry(source="project/second.py", destination="second.py"),
        ),
    )

    assert first.read_text(encoding="utf-8") == "new new\n"
    assert second.read_text(encoding="utf-8") == "new\n"
    assert result.changed == 2
    assert result.count == 3
    assert [(file.source, file.destination, file.count) for file in result.files] == [
        ("project/first.py", "first.py", 2),
        ("project/second.py", "second.py", 1),
    ]


def test_required_replace_fails_on_no_op(tmp_path: Path):
    (tmp_path / "module_test.py").write_text("from new import A\n", encoding="utf-8")

    with pytest.raises(
        TransformError,
        match=(
            r"^Transformation 'replace-import' made no changes: "
            r"found files, but no replacement text$"
        ),
    ):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="replace-import",
                    type="replace",
                    path="module_test.py",
                    before="from old import",
                    after="from new import",
                ),
            ),
        )


def test_optional_replace_allows_no_op(tmp_path: Path):
    path = tmp_path / "module_test.py"
    path.write_text("from new import A\n", encoding="utf-8")

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="replace-import",
                type="replace",
                path="module_test.py",
                before="from old import",
                after="from new import",
                required=False,
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "from new import A\n"
    assert result.changed == 0
    assert result.count == 0
    assert result.files == ()


def test_module_replace_rewrites_every_spelling_in_one_pass(tmp_path: Path):
    path = tmp_path / "mod.py"
    path.write_text(
        "from internal.lib import userdirs\n"
        "from internal.lib.userdirs import data_dir\n"
        'lazy_import("internal.lib.userdirs")\n'
        "from internal.lib import userdirs_fixture\n",
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="userdirs",
                type="replace",
                path="mod.py",
                before="internal.lib.userdirs",
                after="pkg.lib.userdirs",
                module=True,
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == (
        "from pkg.lib import userdirs\n"
        "from pkg.lib.userdirs import data_dir\n"
        'lazy_import("pkg.lib.userdirs")\n'
        "from internal.lib import userdirs_fixture\n"
    )
    assert result.count == 3


def _replace_rule(rule_id: str, before: str, after: str) -> Transform:
    return Transform(
        id=rule_id,
        type="replace",
        path="*.py",
        before=before,
        after=after,
    )


def test_adjacent_replaces_each_see_what_the_earlier_ones_wrote(tmp_path: Path):
    """A run of replaces is applied file by file, yet each rule reads its
    predecessors' output and reports only its own edits.
    """
    first = tmp_path / "a.py"
    first.write_text("x x\n", encoding="utf-8")
    second = tmp_path / "b.py"
    second.write_text("y\n", encoding="utf-8")

    reports = apply_transforms(
        tmp_path,
        (_replace_rule("x-to-y", "x", "y"), _replace_rule("y-to-z", "y", "z")),
    )

    assert first.read_text(encoding="utf-8") == "z z\n"
    assert second.read_text(encoding="utf-8") == "z\n"
    assert [(r.id, r.changed, r.count) for r in reports] == [
        ("x-to-y", 1, 2),
        ("y-to-z", 2, 3),
    ]
    assert [file.destination for file in reports[1].files] == ["a.py", "b.py"]


def test_a_run_that_restores_a_file_leaves_it_unwritten(tmp_path: Path):
    """The file is written once at the end of the run, and not at all if the
    run's edits cancel out.
    """
    path = tmp_path / "a.py"
    path.write_text("x\n", encoding="utf-8")
    os.utime(path, ns=(1_000_000_000, 1_000_000_000))

    reports = apply_transforms(
        tmp_path,
        (_replace_rule("there", "x", "y"), _replace_rule("back", "y", "x")),
    )

    assert path.read_text(encoding="utf-8") == "x\n"
    assert path.stat().st_mtime_ns == 1_000_000_000
    assert [r.changed for r in reports] == [1, 1]


def test_a_run_raises_the_failure_applying_rules_one_by_one_would_raise_first(
    tmp_path: Path,
):
    """An earlier rule's no-op is reported before a later rule's bad config."""
    (tmp_path / "a.py").write_text("x\n", encoding="utf-8")

    with pytest.raises(TransformError, match=r"^Transformation 'idle' made no changes"):
        apply_transforms(
            tmp_path,
            (_replace_rule("idle", "absent", "y"), _replace_rule("empty", "", "y")),
        )
    with pytest.raises(TransformError, match=r"^Transformation 'empty' before must"):
        apply_transforms(
            tmp_path,
            (_replace_rule("fine", "x", "y"), _replace_rule("empty", "", "y")),
        )


def test_replace_rejects_empty_before(tmp_path: Path):
    (tmp_path / "module_test.py").write_text("value\n", encoding="utf-8")

    with pytest.raises(TransformError, match="non-empty"):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="replace-empty",
                    type="replace",
                    path="module_test.py",
                    before="",
                    after="new",
                ),
            ),
        )


def test_strip_block_removes_inclusive_markers(tmp_path: Path):
    path = tmp_path / "README.md"
    path.write_text(
        "public\n\n"
        "<!-- copybarista:strip:start -->\n"
        "internal\n"
        "<!-- copybarista:strip:end -->\n\n"
        "more public\n",
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="strip-readme",
                type="strip_block",
                path="README.md",
                start="<!-- copybarista:strip:start -->",
                end="<!-- copybarista:strip:end -->",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "public\n\nmore public\n"
    assert result.changed == 1
    assert result.count == 1
    assert [(file.source, file.destination, file.count) for file in result.files] == [
        ("README.md", "README.md", 1),
    ]


def test_strip_block_removes_an_indented_block_whole_line(tmp_path: Path):
    """An indented block must not leave its leading whitespace behind.

    ``find`` returns the marker's offset, so the indent before it survived the
    cut as a whitespace-only line. ``ruff_format`` then deleted that stub on
    export, and no reversal could reproduce the public text from the stubbed
    form -- an ordinary public edit wedged the import.
    """
    path = tmp_path / "m.py"
    path.write_text(
        "def f():\n"
        "    keep = 1\n"
        "    # copybarista:internal:start\n"
        "    secret = 2\n"
        "    # copybarista:internal:end\n"
        "    return keep\n",
        encoding="utf-8",
    )

    apply_transforms(
        tmp_path,
        (
            Transform(
                id="strip-py",
                type="strip_block",
                path="m.py",
                start="# copybarista:internal:start",
                end="# copybarista:internal:end",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == (
        "def f():\n    keep = 1\n    return keep\n"
    )


def test_strip_block_reports_blocks_removed(tmp_path: Path):
    path = tmp_path / "README.md"
    path.write_text(
        "public\n"
        "<!-- copybarista:strip:start -->\n"
        "internal one\n"
        "<!-- copybarista:strip:end -->\n"
        "middle\n"
        "<!-- copybarista:strip:start -->\n"
        "internal two\n"
        "<!-- copybarista:strip:end -->\n"
        "more public\n",
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="strip-readme",
                type="strip_block",
                path="README.md",
                start="<!-- copybarista:strip:start -->",
                end="<!-- copybarista:strip:end -->",
            ),
        ),
        files=(_entry(source="project/README.md", destination="README.md"),),
    )

    assert path.read_text(encoding="utf-8") == "public\nmiddle\nmore public\n"
    assert result.changed == 1
    assert result.count == 2
    assert [(file.source, file.destination, file.count) for file in result.files] == [
        ("project/README.md", "README.md", 2),
    ]


def test_strip_block_fails_when_markers_are_missing(tmp_path: Path):
    (tmp_path / "README.md").write_text("public\n", encoding="utf-8")

    with pytest.raises(TransformError, match="marker"):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="strip-readme",
                    type="strip_block",
                    path="README.md",
                    start="<!-- copybarista:strip:start -->",
                    end="<!-- copybarista:strip:end -->",
                ),
            ),
        )


def test_strip_block_rejects_empty_markers(tmp_path: Path):
    (tmp_path / "README.md").write_text("public\n", encoding="utf-8")

    with pytest.raises(TransformError, match="non-empty"):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="strip-readme",
                    type="strip_block",
                    path="README.md",
                    start="",
                    end="<!-- copybarista:strip:end -->",
                ),
            ),
        )


def test_strip_block_rejects_reversed_markers(tmp_path: Path):
    (tmp_path / "README.md").write_text(
        "<!-- copybarista:strip:end -->\n"
        "public\n"
        "<!-- copybarista:strip:start -->\n"
        "internal\n"
        "<!-- copybarista:strip:end -->\n",
        encoding="utf-8",
    )

    with pytest.raises(TransformError, match="before start"):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="strip-readme",
                    type="strip_block",
                    path="README.md",
                    start="<!-- copybarista:strip:start -->",
                    end="<!-- copybarista:strip:end -->",
                ),
            ),
        )


def test_strip_block_rejects_nested_start_marker(tmp_path: Path):
    (tmp_path / "README.md").write_text("A1A2B3B4", encoding="utf-8")

    with pytest.raises(TransformError, match="nested start"):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="strip-readme",
                    type="strip_block",
                    path="README.md",
                    start="A",
                    end="B",
                ),
            ),
        )


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("keep\n# S\nsecret\n", "did not find end marker"),
        # The nested start is the NEXT one after the block opens, not the last.
        ("# S\na\n# S\nb\n# E\n# S\nc\n# E\n", "nested start"),
    ],
)
def test_strip_block_names_a_malformed_block(
    tmp_path: Path,
    source: str,
    message: str,
) -> None:
    (tmp_path / "m.py").write_text(source, encoding="utf-8")

    with pytest.raises(TransformError, match=message):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="x",
                    type="strip_block",
                    path="m.py",
                    start="# S",
                    end="# E",
                ),
            ),
        )


@pytest.mark.parametrize(
    ("source", "start", "end", "exported"),
    [
        # The scan resumes where it cut, so a marker the cut itself spells is text.
        ("## S\nx\n# E S\n", "# S", "# E", "# S\n"),
        # One repeated marker fences a block, as does an end extending its start.
        ("a\n# --\nsecret\n# --\nb\n", "# --", "# --", "a\nb\n"),
        ("a\n# int\nsecret\n# int end\nb\n", "# int", "# int end", "a\nb\n"),
        # A blank first line survives a block that runs to the end of the file.
        ("\n# S\nx\n# E", "# S", "# E", "\n"),
    ],
)
def test_strip_block_export_matches_the_reverse_import_oracle(
    tmp_path: Path,
    source: str,
    start: str,
    end: str,
    exported: str,
) -> None:
    """The file transform and ``strip_source_text`` strip the same way.

    The reverse import re-inserts the regions ``strip_source_text`` reports, so
    an export that strips differently from it cannot be imported back.
    """
    transform = Transform(id="x", type="strip_block", path="m.py", start=start, end=end)
    path = tmp_path / "m.py"
    path.write_text(source, encoding="utf-8")

    apply_transforms(tmp_path, (transform,))

    assert path.read_text(encoding="utf-8") == exported
    assert strip_source_text(source, transform) == exported


def test_strip_block_non_inclusive_preserves_spacing(tmp_path: Path):
    path = tmp_path / "README.md"
    path.write_text(
        "public\n"
        "<!-- copybarista:strip:start -->\n"
        "internal\n"
        "<!-- copybarista:strip:end -->\n"
        "more public\n",
        encoding="utf-8",
    )

    apply_transforms(
        tmp_path,
        (
            Transform(
                id="strip-readme",
                type="strip_block",
                path="README.md",
                start="<!-- copybarista:strip:start -->",
                end="<!-- copybarista:strip:end -->",
                inclusive=False,
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == (
        "public\n<!-- copybarista:strip:end -->\nmore public\n"
    )


def test_strip_block_non_inclusive_handles_repeated_blocks(tmp_path: Path):
    path = tmp_path / "README.md"
    path.write_text(
        "public\n"
        "<!-- copybarista:strip:start -->\n"
        "internal one\n"
        "<!-- copybarista:strip:end -->\n"
        "middle\n"
        "<!-- copybarista:strip:start -->\n"
        "internal two\n"
        "<!-- copybarista:strip:end -->\n"
        "done\n",
        encoding="utf-8",
    )

    reports = apply_transforms(
        tmp_path,
        (
            Transform(
                id="strip-readme",
                type="strip_block",
                path="README.md",
                start="<!-- copybarista:strip:start -->",
                end="<!-- copybarista:strip:end -->",
                inclusive=False,
            ),
        ),
    )

    assert reports[0].count == 2
    assert path.read_text(encoding="utf-8") == (
        "public\n"
        "<!-- copybarista:strip:end -->\n"
        "middle\n"
        "<!-- copybarista:strip:end -->\n"
        "done\n"
    )


def test_replace_required_reports_symlink_only_match(tmp_path: Path):
    target = tmp_path / "target.txt"
    target.write_text("old\n", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(target)

    with pytest.raises(
        TransformError,
        match=r"^Transformation 'replace-link' made no changes: only matched symlinks$",
    ):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="replace-link",
                    type="replace",
                    path="link.txt",
                    before="old",
                    after="new",
                ),
            ),
        )


def test_matching_binary_file_fails_clearly(tmp_path: Path):
    (tmp_path / "asset.bin").write_bytes(b"\xff\xfeold")

    with pytest.raises(TransformError, match="UTF-8"):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="replace-binary",
                    type="replace",
                    path="asset.bin",
                    before="old",
                    after="new",
                ),
            ),
        )


def test_move_renames_file(tmp_path: Path):
    (tmp_path / "old").mkdir()
    src = tmp_path / "old" / "readme.md"
    src.write_text("hello\n", encoding="utf-8")

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="move-readme",
                type="move",
                path="old/readme.md",
                destination="new/readme.md",
            ),
        ),
    )

    assert not src.exists()
    assert (tmp_path / "new" / "readme.md").read_text(encoding="utf-8") == "hello\n"
    assert result.changed == 1
    assert result.count == 1


def test_move_renames_directory(tmp_path: Path):
    (tmp_path / "old" / "sub").mkdir(parents=True)
    (tmp_path / "old" / "a.txt").write_text("a\n", encoding="utf-8")
    (tmp_path / "old" / "sub" / "b.txt").write_text("b\n", encoding="utf-8")

    (result,) = apply_transforms(
        tmp_path,
        (Transform(id="move-dir", type="move", path="old", destination="new"),),
    )

    assert not (tmp_path / "old").exists()
    assert (tmp_path / "new" / "a.txt").read_text(encoding="utf-8") == "a\n"
    assert (tmp_path / "new" / "sub" / "b.txt").read_text(encoding="utf-8") == "b\n"
    assert result.changed == 2
    assert result.count == 2


def test_required_move_fails_when_source_missing(tmp_path: Path):
    with pytest.raises(TransformError, match="no files"):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="move-missing",
                    type="move",
                    path="nonexistent.md",
                    destination="target.md",
                ),
            ),
        )


def test_optional_move_allows_missing_source(tmp_path: Path):
    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="move-missing",
                type="move",
                path="nonexistent.md",
                destination="target.md",
                required=False,
            ),
        ),
    )

    assert result.changed == 0
    assert result.count == 0
    assert result.files == ()


def test_strip_block_if_else_uncomments_else_branch(tmp_path: Path):
    path = tmp_path / "config.py"
    path.write_text(
        "before\n"
        "# copybarista:if internal\n"
        "INTERNAL = True\n"
        "# copybarista:else\n"
        "# INTERNAL = False\n"
        "# copybarista:endif\n"
        "after\n",
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="conditional",
                type="strip_block",
                path="config.py",
                start="# copybarista:if internal",
                end="# copybarista:endif",
                else_marker="# copybarista:else",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "before\nINTERNAL = False\nafter\n"
    assert result.changed == 1
    assert result.count == 1


def test_strip_block_if_else_multiple_lines(tmp_path: Path):
    path = tmp_path / "config.py"
    path.write_text(
        "# copybarista:if internal\n"
        'X = "wide"\n'
        'Y = "internal"\n'
        "# copybarista:else\n"
        '# X = "narrow"\n'
        '# Y = "public"\n'
        "# copybarista:endif\n",
        encoding="utf-8",
    )

    apply_transforms(
        tmp_path,
        (
            Transform(
                id="conditional",
                type="strip_block",
                path="config.py",
                start="# copybarista:if internal",
                end="# copybarista:endif",
                else_marker="# copybarista:else",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == 'X = "narrow"\nY = "public"\n'


def test_strip_block_if_else_repeated_blocks(tmp_path: Path):
    path = tmp_path / "config.py"
    path.write_text(
        "a = 1\n"
        "# copybarista:if internal\n"
        "b = 2\n"
        "# copybarista:else\n"
        "# b = 3\n"
        "# copybarista:endif\n"
        "c = 4\n"
        "# copybarista:if internal\n"
        "d = 5\n"
        "# copybarista:else\n"
        "# d = 6\n"
        "# copybarista:endif\n"
        "e = 7\n",
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="conditional",
                type="strip_block",
                path="config.py",
                start="# copybarista:if internal",
                end="# copybarista:endif",
                else_marker="# copybarista:else",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "a = 1\nb = 3\nc = 4\nd = 6\ne = 7\n"
    assert result.count == 2


def test_strip_block_if_else_preserves_indented_comments(tmp_path: Path):
    """Lines with # that aren't comment prefixes should be preserved."""
    path = tmp_path / "config.py"
    path.write_text(
        "# copybarista:if internal\n"
        "x = 1\n"
        "# copybarista:else\n"
        "#     x = 2\n"
        "# copybarista:endif\n",
        encoding="utf-8",
    )

    apply_transforms(
        tmp_path,
        (
            Transform(
                id="conditional",
                type="strip_block",
                path="config.py",
                start="# copybarista:if internal",
                end="# copybarista:endif",
                else_marker="# copybarista:else",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "    x = 2\n"


def test_strip_block_if_else_indented_block(tmp_path: Path):
    """Else branch with indented # comments uncomments correctly."""
    path = tmp_path / "module.py"
    path.write_text(
        "class Foo:\n"
        "    @property\n"
        "    # copybarista:if internal\n"
        "    def internal_name(self) -> bool:\n"
        '        """Internal doc."""\n'
        "    # copybarista:else\n"
        "    # def public_name(self) -> bool:\n"
        '    #     """Public doc."""\n'
        "    # copybarista:endif\n"
        "        return False\n",
        encoding="utf-8",
    )

    apply_transforms(
        tmp_path,
        (
            Transform(
                id="conditional",
                type="strip_block",
                path="module.py",
                start="# copybarista:if internal",
                end="# copybarista:endif",
                else_marker="# copybarista:else",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == (
        "class Foo:\n"
        "    @property\n"
        "    def public_name(self) -> bool:\n"
        '        """Public doc."""\n'
        "        return False\n"
    )


def test_strip_block_if_else_missing_else_marker_raises(tmp_path: Path):
    path = tmp_path / "config.py"
    path.write_text(
        "# copybarista:if internal\nx = 1\n# copybarista:endif\n",
        encoding="utf-8",
    )

    with pytest.raises(TransformError, match="else marker"):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="conditional",
                    type="strip_block",
                    path="config.py",
                    start="# copybarista:if internal",
                    end="# copybarista:endif",
                    else_marker="# copybarista:else",
                ),
            ),
        )


def test_internal_lines_removes_marked_lines(tmp_path: Path):
    path = tmp_path / "module.py"
    path.write_text(
        "from foo import Bar  # copybarista:internal\n"
        "from baz import Qux\n"
        "import internal  # copybarista:internal\n"
        "x = 1\n",
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="omit-internal",
                type="internal_lines",
                path="module.py",
                start="# copybarista:internal",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "from baz import Qux\nx = 1\n"
    assert result.changed == 1
    assert result.count == 2
    assert [(f.source, f.destination, f.count) for f in result.files] == [
        ("module.py", "module.py", 2),
    ]


def test_internal_lines_marker_does_not_claim_longer_block_marker(tmp_path: Path):
    """The line marker must not match a block marker it is a prefix of.

    ``# copybarista:internal`` is a prefix of the block markers
    ``# copybarista:internal:start`` / ``:end``. A bare substring test would make
    the ``internal_lines`` transform strip those block-marker lines too, which on
    reverse-import reinserts them out of order and corrupts the tree. The line
    marker matches ONLY when it is not immediately followed by ``:``.
    """
    path = tmp_path / "module.py"
    path.write_text(
        "keep_me = 1\n"
        "# copybarista:internal:start\n"
        "block_body = 2\n"
        "# copybarista:internal:end\n"
        "drop_me = 3  # copybarista:internal\n"
        "keep_me_too = 4\n",
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="omit-internal",
                type="internal_lines",
                path="module.py",
                start="# copybarista:internal",
            ),
        ),
    )

    # Only the bare-marker line is removed; the block-marker lines stay untouched.
    assert path.read_text(encoding="utf-8") == (
        "keep_me = 1\n"
        "# copybarista:internal:start\n"
        "block_body = 2\n"
        "# copybarista:internal:end\n"
        "keep_me_too = 4\n"
    )
    assert result.count == 1


def test_internal_lines_across_multiple_files(tmp_path: Path):
    (tmp_path / "a.py").write_text(
        "keep\nomit  # copybarista:internal\n",
        encoding="utf-8",
    )
    (tmp_path / "b.py").write_text("# copybarista:internal\nkeep\n", encoding="utf-8")

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="omit-multi",
                type="internal_lines",
                path="*.py",
                start="# copybarista:internal",
            ),
        ),
    )

    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "keep\n"
    assert (tmp_path / "b.py").read_text(encoding="utf-8") == "keep\n"
    assert result.changed == 2
    assert result.count == 2


def test_internal_lines_required_fails_when_no_marker_found(tmp_path: Path):
    (tmp_path / "clean.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(TransformError, match="marker"):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="omit-missing",
                    type="internal_lines",
                    path="clean.py",
                    start="# copybarista:internal",
                ),
            ),
        )


def test_internal_lines_optional_allows_no_matches(tmp_path: Path):
    path = tmp_path / "clean.py"
    path.write_text("x = 1\n", encoding="utf-8")

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="omit-optional",
                type="internal_lines",
                path="clean.py",
                start="# copybarista:internal",
                required=False,
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "x = 1\n"
    assert result.changed == 0
    assert result.count == 0


def test_ruff_format_uses_current_python_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []

    class FakeRunner:
        def run(self, argv: list[str], **_: object) -> object:
            calls.append(argv)
            return object()

    monkeypatch.setattr(transforms, "CommandRunner", FakeRunner)
    (tmp_path / "module.py").write_text("x = 1\n", encoding="utf-8")

    apply_transforms(tmp_path, (Transform(id="ruff", type="ruff_format", path="."),))

    assert calls == [
        [
            sys.executable,
            "-m",
            "ruff",
            "format",
            "--no-cache",
            "--config",
            "format.skip-magic-trailing-comma = true",
            ".",
        ],
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--fix",
            "--extend-select",
            "COM812",
            "--exit-zero",
            "--no-cache",
            ".",
        ],
        [sys.executable, "-m", "ruff", "format", "--no-cache", "."],
    ]


def test_ruff_format_reports_a_same_size_rewrite_within_one_tick(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Quote normalization keeps the size; a coarse clock keeps the mtime.

    The transform before ``ruff_format`` writes the file milliseconds before
    ruff starts, so on a filesystem stamping whole seconds ruff's rewrite lands
    in the same tick, and a report built from size and mtime leaves it out.
    """
    module = tmp_path / "module.py"
    module.write_text("x = 'a'\n", encoding="utf-8")
    monkeypatch.setattr(
        transforms,
        "CommandRunner",
        partial(_Rewriter, path=module, text='x = "a"\n', keep_mtime=True),
    )

    (report,) = apply_transforms(
        tmp_path,
        (Transform(id="ruff", type="ruff_format", path="."),),
    )

    assert [file.destination for file in report.files] == ["module.py"]


def test_ruff_format_of_a_directory_with_no_files_reports_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An empty target has no newest tick, and nothing for ruff to change."""
    (tmp_path / "empty").mkdir()

    class IdleRunner:
        def run(self, argv: list[str], **_: object) -> object:
            del argv
            return object()

    monkeypatch.setattr(transforms, "CommandRunner", IdleRunner)

    (report,) = apply_transforms(
        tmp_path,
        (Transform(id="ruff", type="ruff_format", path="empty"),),
    )

    assert (report.changed, report.count, report.files) == (0, 0, ())


def test_ruff_format_reports_only_files_whose_bytes_changed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A file read because it was the newest is reported only if it changed.

    Ruff's rewrite of ``other.py`` makes it the newest file, so ``module.py``
    leaves the newest tick during the run; that alone is not a change.
    """
    module = tmp_path / "module.py"
    module.write_text("x = 1\n", encoding="utf-8")
    other = tmp_path / "other.py"
    other.write_text("y = 'b'\n", encoding="utf-8")
    os.utime(other, ns=(2_000_000_000, 2_000_000_000))
    monkeypatch.setattr(
        transforms,
        "CommandRunner",
        partial(_Rewriter, path=other, text='y = "b"\n', keep_mtime=False),
    )

    (report,) = apply_transforms(
        tmp_path,
        (Transform(id="ruff", type="ruff_format", path="."),),
    )

    assert [file.destination for file in report.files] == ["other.py"]


def test_uncomment_single_line(tmp_path: Path):
    path = tmp_path / "setup.cfg"
    path.write_text(
        '    "requests",\n    # "imagesize",  # copybarista:external\n    "click",\n',
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="uncomment-ext",
                type="uncomment",
                path="setup.cfg",
                start="# copybarista:external",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == (
        '    "requests",\n    "imagesize",\n    "click",\n'
    )
    assert result.changed == 1
    assert result.count == 1


def test_uncomment_single_line_multiple_matches(tmp_path: Path):
    path = tmp_path / "deps.txt"
    path.write_text(
        "keep\n# foo  # copybarista:external\nmiddle\n# bar  # copybarista:external\n",
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="uncomment-ext",
                type="uncomment",
                path="deps.txt",
                start="# copybarista:external",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "keep\nfoo\nmiddle\nbar\n"
    assert result.count == 2


def test_uncomment_block(tmp_path: Path):
    path = tmp_path / "pyproject.toml"
    path.write_text(
        "deps = [\n"
        "# copybarista:external:start\n"
        '#     "imagesize",\n'
        '#     "numpy",\n'
        "# copybarista:external:end\n"
        "]\n",
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="uncomment-block",
                type="uncomment",
                path="pyproject.toml",
                start="# copybarista:external:start",
                end="# copybarista:external:end",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == (
        'deps = [\n    "imagesize",\n    "numpy",\n]\n'
    )
    assert result.changed == 1
    assert result.count == 1


def test_uncomment_block_multiple(tmp_path: Path):
    path = tmp_path / "config.py"
    path.write_text(
        "a = 1\n"
        "# copybarista:external:start\n"
        "# b = 2\n"
        "# copybarista:external:end\n"
        "c = 3\n"
        "# copybarista:external:start\n"
        "# d = 4\n"
        "# copybarista:external:end\n"
        "e = 5\n",
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="uncomment-block",
                type="uncomment",
                path="config.py",
                start="# copybarista:external:start",
                end="# copybarista:external:end",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n"
    assert result.count == 2


def test_uncomment_inline_ignores_block_marker_lines(tmp_path: Path):
    # The inline external marker (start="# copybarista:external", no end) is a
    # prefix of the block markers ":external:start"/":end". The inline transform
    # must NOT claim those block-marker lines -- they belong to the paired block
    # uncomment transform, which runs first in the real config. Without the
    # not-followed-by-":" token guard, the inline split would truncate a
    # ":external:start" line at "# copybarista:external", corrupting it.
    path = tmp_path / "cli.py"
    path.write_text(
        "candidates = (\n"
        '    # "AnthropicCLI",  # copybarista:external\n'
        "    # copybarista:external:start\n"
        '    # "Other",\n'
        "    # copybarista:external:end\n"
        ")\n",
        encoding="utf-8",
    )

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="uncomment-inline",
                type="uncomment",
                path="cli.py",
                start="# copybarista:external",
            ),
        ),
    )

    # Only the inline line is uncommented; both block-marker lines and the
    # commented body between them are left verbatim for the block transform.
    assert path.read_text(encoding="utf-8") == (
        "candidates = (\n"
        '    "AnthropicCLI",\n'
        "    # copybarista:external:start\n"
        '    # "Other",\n'
        "    # copybarista:external:end\n"
        ")\n"
    )
    assert result.count == 1


def test_uncomment_block_missing_end_raises(tmp_path: Path):
    path = tmp_path / "config.py"
    path.write_text("# copybarista:external:start\n# x = 1\n", encoding="utf-8")

    with pytest.raises(TransformError, match="end marker"):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="uncomment-block",
                    type="uncomment",
                    path="config.py",
                    start="# copybarista:external:start",
                    end="# copybarista:external:end",
                ),
            ),
        )


@pytest.mark.parametrize(
    ("source", "uncommented"),
    [
        # An empty block drops just its two marker lines.
        ("# S\n# E\ny = 2\n", "y = 2\n"),
        # The end is sought after the start line, which may name it.
        ("# S -- through # E\n# x = 1\n# E\ny = 2\n", "x = 1\ny = 2\n"),
    ],
)
def test_uncomment_block_closes_at_the_next_end_marker(
    source: str,
    uncommented: str,
) -> None:
    transform = Transform(id="x", type="uncomment", path="m.py", start="# S", end="# E")

    assert uncomment_source_text(source, transform) == (uncommented, 1)


@pytest.mark.parametrize(
    ("source", "uncommented"),
    [
        ("", ""),
        ("y = 2", "y = 2"),
        ("# x = 1  # MARK\n\ny = 2", "x = 1\n\ny = 2"),
        ("# x = 1  # MARK\n\ny = 2\n", "x = 1\n\ny = 2\n"),
    ],
)
def test_uncomment_keeps_the_ending_it_was_given(source: str, uncommented: str) -> None:
    """Uncommenting rewrites marked lines only, never how the text ends.

    An empty text used to come back as a lone newline.
    """
    transform = Transform(id="x", type="uncomment", path="m.py", start="# MARK")

    assert uncomment_source_text(source, transform)[0] == uncommented


@pytest.mark.parametrize(
    ("source", "exported"),
    [
        ("", ""),
        ("a\n# IF\nx\n# ELSE\n# y\n# END\nb", "a\ny\nb"),
        ("a\n# IF\nx\n# ELSE\n# y\n# END\nb\n", "a\ny\nb\n"),
    ],
)
def test_strip_block_if_else_keeps_the_ending_it_was_given(
    source: str,
    exported: str,
) -> None:
    """The ``else`` strip rewrites its blocks only, never how the text ends.

    An empty text used to come back as a lone newline.
    """
    transform = Transform(
        id="x",
        type="strip_block",
        path="m.py",
        start="# IF",
        end="# END",
        else_marker="# ELSE",
    )

    assert strip_source_text(source, transform) == exported


def test_uncomment_required_fails_when_no_marker_found(tmp_path: Path):
    (tmp_path / "clean.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(TransformError, match="marker"):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="uncomment-missing",
                    type="uncomment",
                    path="clean.py",
                    start="# copybarista:external",
                ),
            ),
        )


def test_uncomment_optional_allows_no_matches(tmp_path: Path):
    path = tmp_path / "clean.py"
    path.write_text("x = 1\n", encoding="utf-8")

    (result,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="uncomment-optional",
                type="uncomment",
                path="clean.py",
                start="# copybarista:external",
                required=False,
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "x = 1\n"
    assert result.changed == 0
    assert result.count == 0


class _Rewriter:
    """Stands in for ruff: its ``format`` call rewrites one file in place.

    As ruff does, it leaves a file it would not change unwritten.
    """

    def __init__(self, *, path: Path, text: str, keep_mtime: bool) -> None:
        self._path = path
        self._text = text
        self._keep_mtime = keep_mtime

    def run(self, argv: list[str], **_: object) -> CommandResult:
        if "format" in argv and self._path.read_text(encoding="utf-8") != self._text:
            mtime_ns = self._path.stat().st_mtime_ns
            self._path.write_text(self._text, encoding="utf-8")
            if self._keep_mtime:
                os.utime(self._path, ns=(mtime_ns, mtime_ns))
        return _INSTALLED


@pytest.mark.parametrize(
    "transform",
    [
        Transform(id="r", type="replace", path="**/m.py", before="X", after="Y"),
        Transform(id="s", type="strip_block", path="**/m.py", start="# S", end="# E"),
        Transform(id="i", type="internal_lines", path="**/m.py", start="# S"),
        Transform(id="u", type="uncomment", path="**/m.py", start="# S"),
    ],
    ids=["replace", "strip_block", "internal_lines", "uncomment"],
)
def test_every_text_transform_honors_one_or_more_globstar(
    tmp_path: Path,
    transform: Transform,
):
    """``**/m.py`` needs at least one directory, so a root ``m.py`` is untouched.

    Dropping the workflow's ``globstar`` anywhere on the way to the matcher
    falls back to ``zero_or_more``, which also rewrites the root file.
    """
    text = "X\n# S\n# X\n# E\n"
    (tmp_path / "sub").mkdir()
    (tmp_path / "m.py").write_text(text, encoding="utf-8")
    (tmp_path / "sub" / "m.py").write_text(text, encoding="utf-8")

    (report,) = apply_transforms(tmp_path, (transform,), globstar="one_or_more")

    assert (tmp_path / "m.py").read_text(encoding="utf-8") == text
    assert (tmp_path / "sub" / "m.py").read_text(encoding="utf-8") != text
    assert [file.destination for file in report.files] == ["sub/m.py"]


def test_apply_transform_alone_walks_root_and_defaults_to_one_or_more(tmp_path: Path):
    """Called without a listing or a globstar, it lists ``root`` itself."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "m.py").write_text("X\n", encoding="utf-8")
    (tmp_path / "sub" / "m.py").write_text("X\n", encoding="utf-8")
    transform = Transform(
        id="swap",
        type="replace",
        path="**/m.py",
        before="X",
        after="Y",
    )

    report = transforms.apply_transform(
        tmp_path,
        transform=transform,
        sources_by_destination={},
    )

    assert (tmp_path / "m.py").read_text(encoding="utf-8") == "X\n"
    assert (tmp_path / "sub" / "m.py").read_text(encoding="utf-8") == "Y\n"
    assert (report.id, report.type, report.path) == ("swap", "replace", "**/m.py")


def test_strip_source_regions_refuses_a_transform_with_no_regions():
    with pytest.raises(
        TransformError,
        match="does not support transform type 'replace'",
    ):
        strip_source_regions(
            "a\n",
            Transform(id="r", type="replace", path="m", before="a", after="b"),
        )


@pytest.mark.parametrize(
    ("text", "start", "message"),
    [
        ("a\n", "", "markers must be non-empty"),
        ("# E\n# S\nx\n# E\n", "# S", "found end marker before start marker"),
        ("# S\nx\n", "# S", "did not find end marker"),
        ("# S\n# S\nx\n# E\n", "# S", "found nested start marker"),
    ],
)
def test_strip_source_regions_names_a_malformed_block(
    text: str,
    start: str,
    message: str,
):
    with pytest.raises(TransformError, match=message):
        strip_source_regions(
            text,
            Transform(id="s", type="strip_block", path="m", start=start, end="# E"),
        )


def _kind(transform: Transform) -> str:
    """Name a case by its transform's type."""
    return transform.type


@pytest.mark.parametrize(
    "transform",
    [
        Transform(id="t", type="replace", path="*.txt", before="a", after="b"),
        Transform(id="t", type="strip_block", path="*.txt", start="# S", end="# E"),
        Transform(id="t", type="internal_lines", path="*.txt", start="# INT"),
        Transform(id="t", type="uncomment", path="*.txt", start="# EXT"),
        Transform(id="t", type="ruff_format", path="missing.py"),
    ],
    ids=_kind,
)
def test_a_required_transform_names_a_path_matching_no_files(
    tmp_path: Path,
    transform: Transform,
):
    (tmp_path / "module.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(
        TransformError,
        match=r"^Transformation 't' .*matched no files$",
    ):
        apply_transforms(tmp_path, (transform,))


def test_an_optional_ruff_format_of_a_missing_path_does_nothing(tmp_path: Path):
    (result,) = apply_transforms(
        tmp_path,
        (Transform(id="t", type="ruff_format", path="missing.py", required=False),),
    )

    assert (result.changed, result.count, result.files) == (0, 0, ())


@pytest.mark.parametrize(
    "transform",
    [
        Transform(
            id="t",
            type="strip_block",
            path="*.py",
            start="# S",
            end="# E",
            required=False,
        ),
        Transform(
            id="t",
            type="internal_lines",
            path="*.py",
            start="# S",
            required=False,
        ),
        Transform(id="t", type="uncomment", path="*.py", start="# S", required=False),
    ],
    ids=_kind,
)
def test_a_text_transform_leaves_a_symlink_and_its_target_alone(
    tmp_path: Path,
    transform: Transform,
):
    target = tmp_path / "target.txt"
    target.write_text("# S\n# x\n# E\n", encoding="utf-8")
    (tmp_path / "link.py").symlink_to(target)

    apply_transforms(tmp_path, (transform,))

    assert (tmp_path / "link.py").is_symlink()
    assert target.read_text(encoding="utf-8") == "# S\n# x\n# E\n"


_BIOME_SETTINGS = '{"$schema": "https://biomejs.dev/schemas/2.6.7/schema.json"}\n'
_BIOME = "/npm/_npx/1/node_modules/.bin/biome"
_INSTALLED = CommandResult(returncode=0, stdout=f"{_BIOME}\n", stderr="")


@pytest.mark.parametrize("npx", ["/usr/bin/npx", None])
def test_biome_format_installs_the_biome_its_settings_name_and_runs_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    npx: str | None,
) -> None:
    calls: list[tuple[list[str], bool, Path | None]] = []

    class FakeRunner:
        def run(
            self,
            argv: list[str],
            *,
            check: bool = True,
            cwd: Path | None = None,
        ) -> CommandResult:
            calls.append((argv, check, cwd))
            return _INSTALLED

    monkeypatch.setattr(transforms, "CommandRunner", FakeRunner)

    def which(name: str) -> str | None:
        return npx if name == "npx" else None

    monkeypatch.setattr(shutil, "which", which)
    (tmp_path / "biome.json").write_text(_BIOME_SETTINGS, encoding="utf-8")
    (tmp_path / "web").mkdir()

    apply_transforms(tmp_path, (Transform(id="b", type="biome_format", path="web"),))

    assert calls == [
        (
            [
                npx or "npx",
                "--yes",
                "--package",
                "@biomejs/biome@2.6.7",
                "-c",
                "command -v biome",
            ],
            True,
            cache_dir() / "rekursiv-ai" / "copybarista",
        ),
        (
            [_BIOME, "format", "--write", "--no-errors-on-unmatched", "web"],
            True,
            tmp_path,
        ),
    ]


def test_an_installed_biome_formats_again_with_no_npm_and_no_lock(
    tmp_path: Path,
) -> None:
    biome = tmp_path / "bin" / "biome"
    biome.parent.mkdir()
    biome.write_bytes(b"")
    calls: list[tuple[str, bool]] = []

    class RecordingRunner(CommandRunner):
        @override
        def run(
            self,
            argv: list[str],
            *,
            check: bool = True,
            cwd: Path | None = None,
        ) -> CommandResult:
            del check, cwd
            calls.append((argv[0], biome_lock_is_free()))
            return CommandResult(returncode=0, stdout=f"{biome}\n", stderr="")

    (tmp_path / "biome.json").write_text(_BIOME_SETTINGS, encoding="utf-8")

    for _ in range(2):
        biome_format(tmp_path, path=".", runner=RecordingRunner())
    biome.unlink()
    biome.write_bytes(b"")
    (cache_dir() / "rekursiv-ai" / "copybarista" / "biome-2.6.7.path").write_bytes(
        b"/gone/biome",
    )
    biome_format(tmp_path, path=".", runner=RecordingRunner())

    npx = shutil.which("npx") or "npx"
    assert calls == [
        (npx, False),
        (str(biome), True),
        (str(biome), True),
        (npx, False),
        (str(biome), True),
    ]


def biome_lock_is_free() -> bool:
    """Return whether a second open of the Biome lock file can take it now."""
    path = cache_dir() / "rekursiv-ai" / "copybarista" / "biome.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


@pytest.mark.parametrize(
    ("transform", "held"),
    [
        (Transform(id="f", type="biome_format", path="."), [True, False]),
        (Transform(id="f", type="ruff_format", path="."), [False, False, False]),
    ],
    ids=["biome_format", "ruff_format"],
)
def test_only_the_biome_install_runs_under_the_biome_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    transform: Transform,
    held: list[bool],
) -> None:
    held_while_running: list[bool] = []

    class LockProbingRunner:
        def run(self, argv: list[str], **_: object) -> CommandResult:
            del argv
            held_while_running.append(not biome_lock_is_free())
            return _INSTALLED

    monkeypatch.setattr(transforms, "CommandRunner", LockProbingRunner)
    (tmp_path / "biome.json").write_text(_BIOME_SETTINGS, encoding="utf-8")
    assert biome_lock_is_free()

    apply_transforms(tmp_path, (transform,))

    assert held_while_running == held
    assert biome_lock_is_free()


def test_concurrent_biome_formats_run_together_and_installs_take_turns(
    tmp_path: Path,
) -> None:
    """Two formats meet inside Biome; held under the lock, neither would arrive."""
    formatting = Barrier(2, timeout=5)
    installs_held: list[bool] = []

    class MeetingRunner(CommandRunner):
        @override
        def run(
            self,
            argv: list[str],
            *,
            check: bool = True,
            cwd: Path | None = None,
        ) -> CommandResult:
            del check, cwd
            if argv[0] == _BIOME:
                formatting.wait()
            else:
                installs_held.append(not biome_lock_is_free())
            return _INSTALLED

    roots = (tmp_path / "a", tmp_path / "b")
    for root in roots:
        root.mkdir()
        (root / "biome.json").write_text(_BIOME_SETTINGS, encoding="utf-8")
    with ThreadPoolExecutor(2) as pool:
        runs = [
            pool.submit(biome_format, root, path=".", runner=MeetingRunner())
            for root in roots
        ]
        for run in runs:
            run.result()

    assert installs_held == [True, True]
    assert biome_lock_is_free()


def test_biome_format_keeps_its_lock_in_the_user_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeRunner:
        def run(self, argv: list[str], **_: object) -> CommandResult:
            del argv
            return _INSTALLED

    monkeypatch.setattr(transforms, "CommandRunner", FakeRunner)
    (tmp_path / "biome.json").write_text(_BIOME_SETTINGS, encoding="utf-8")

    apply_transforms(tmp_path, (Transform(id="b", type="biome_format", path="."),))

    # Listed, not probed: a case-insensitive filesystem resolves a miscased path.
    assert sorted(
        path.relative_to(cache_dir()).as_posix() for path in cache_dir().rglob("*")
    ) == [
        "rekursiv-ai",
        "rekursiv-ai/copybarista",
        "rekursiv-ai/copybarista/biome-2.6.7.path",
        "rekursiv-ai/copybarista/biome.lock",
    ]
    assert (
        cache_dir() / "rekursiv-ai" / "copybarista" / "biome-2.6.7.path"
    ).read_bytes() == _BIOME.encode()


def test_biome_format_raises_on_a_failed_run_only_when_checked(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def failed_run(argv: list[str], **_: object) -> CompletedProcess[str]:
        return CompletedProcess(argv, returncode=1, stdout="", stderr="biome failed")

    monkeypatch.setattr(subprocess, "run", failed_run)
    (tmp_path / "biome.json").write_text(_BIOME_SETTINGS, encoding="utf-8")

    biome_format(tmp_path, path=".", runner=CommandRunner(), check=False)
    with pytest.raises(ExportError, match="biome failed"):
        biome_format(tmp_path, path=".", runner=CommandRunner())
    assert list((cache_dir() / "rekursiv-ai" / "copybarista").iterdir()) == [
        cache_dir() / "rekursiv-ai" / "copybarista" / "biome.lock",
    ]


def test_a_failed_format_after_an_install_raises_only_when_checked(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def format_fails(argv: list[str], **_: object) -> CompletedProcess[str]:
        if argv[0] == _BIOME:
            return CompletedProcess(argv, returncode=1, stdout="", stderr="bad js")
        return CompletedProcess(argv, returncode=0, stdout=f"{_BIOME}\n", stderr="")

    monkeypatch.setattr(subprocess, "run", format_fails)
    (tmp_path / "biome.json").write_text(_BIOME_SETTINGS, encoding="utf-8")

    biome_format(tmp_path, path=".", runner=CommandRunner(), check=False)
    with pytest.raises(ExportError, match="bad js"):
        biome_format(tmp_path, path=".", runner=CommandRunner())


def test_an_install_finished_while_waiting_for_the_lock_is_not_repeated(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    biome = tmp_path / "biome"
    biome.write_bytes(b"")
    record = cache_dir() / "rekursiv-ai" / "copybarista" / "biome-2.6.7.path"
    flock = fcntl.flock
    calls: list[str] = []

    def another_install_finishes_first(lock: TextIO, operation: int) -> None:
        record.write_bytes(str(biome).encode())
        flock(lock, operation)

    class RecordingRunner(CommandRunner):
        @override
        def run(
            self,
            argv: list[str],
            *,
            check: bool = True,
            cwd: Path | None = None,
        ) -> CommandResult:
            del check, cwd
            calls.append(argv[0])
            return _INSTALLED

    monkeypatch.setattr(fcntl, "flock", another_install_finishes_first)
    (tmp_path / "biome.json").write_text(_BIOME_SETTINGS, encoding="utf-8")

    biome_format(tmp_path, path=".", runner=RecordingRunner())

    assert calls == [str(biome)]


def test_biome_format_reports_the_files_biome_rewrote(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "biome.json").write_text(_BIOME_SETTINGS, encoding="utf-8")
    app = tmp_path / "app.ts"
    app.write_text("const a = [1,2]\n", encoding="utf-8")
    monkeypatch.setattr(
        transforms,
        "CommandRunner",
        partial(_Rewriter, path=app, text="const a = [1, 2];\n", keep_mtime=False),
    )

    (report,) = apply_transforms(
        tmp_path,
        (Transform(id="b", type="biome_format", path="."),),
    )

    assert [file.destination for file in report.files] == ["app.ts"]


@pytest.mark.parametrize(
    "settings",
    [
        None,
        "{}\n",
        '{"$schema": "./node_modules/@biomejs/biome/configuration_schema.json"}\n',
        "[]\n",
    ],
    ids=["missing", "no-schema", "local-schema", "not-an-object"],
)
def test_biome_format_needs_settings_naming_a_biome_version(
    tmp_path: Path,
    settings: str | None,
) -> None:
    if settings is not None:
        (tmp_path / "biome.json").write_text(settings, encoding="utf-8")

    with pytest.raises(TransformError, match=r"biome\.json whose \$schema names"):
        apply_transforms(tmp_path, (Transform(id="b", type="biome_format", path="."),))


def test_biome_format_of_a_missing_path_is_an_error_only_when_required(
    tmp_path: Path,
) -> None:
    (optional,) = apply_transforms(
        tmp_path,
        (Transform(id="b", type="biome_format", path="web", required=False),),
    )
    assert (optional.changed, optional.files) == (0, ())
    with pytest.raises(TransformError, match="matched no files"):
        apply_transforms(
            tmp_path,
            (Transform(id="b", type="biome_format", path="web"),),
        )


def test_biome_format_reports_a_failed_biome_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FailingRunner:
        def run(self, argv: list[str], **_: object) -> CommandResult:
            if argv[0] == _BIOME:
                raise ExportError(f"{argv[1]} exited 1")
            return _INSTALLED

    monkeypatch.setattr(transforms, "CommandRunner", FailingRunner)
    (tmp_path / "biome.json").write_text(_BIOME_SETTINGS, encoding="utf-8")

    with pytest.raises(TransformError, match="biome_format failed: format exited 1"):
        apply_transforms(tmp_path, (Transform(id="b", type="biome_format", path="."),))


def test_ruff_format_reports_a_failed_ruff_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    class FailingRunner:
        def run(self, argv: list[str], **_: object) -> object:
            if argv[3] == "check":
                raise ExportError(f"{argv[3]} exited 2")
            return object()

    monkeypatch.setattr(transforms, "CommandRunner", FailingRunner)
    (tmp_path / "module.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(TransformError, match="ruff_format failed: check exited 2"):
        apply_transforms(
            tmp_path,
            (Transform(id="ruff", type="ruff_format", path="module.py"),),
        )


def test_ruff_format_of_one_file_reports_it_when_ruff_changes_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    module = tmp_path / "module.py"
    module.write_text("x=1\n", encoding="utf-8")

    class FormattingRunner:
        def run(self, argv: list[str], **_: object) -> object:
            if argv[3] == "format" and module.read_text(encoding="utf-8") != "x = 1\n":
                module.write_text("x = 1\n", encoding="utf-8")
            return object()

    monkeypatch.setattr(transforms, "CommandRunner", FormattingRunner)

    (result,) = apply_transforms(
        tmp_path,
        (Transform(id="ruff", type="ruff_format", path="module.py"),),
    )

    assert [entry.destination for entry in result.files] == ["module.py"]


def test_ruff_format_that_never_settles_names_the_files_it_still_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A round that still changes files at the cap fails; it never ships unsettled."""
    calls: list[list[str]] = []
    growing = (tmp_path / "module.py", tmp_path / "other.py")
    for path in (*growing, tmp_path / "settled.py"):
        path.write_text("x = 1\n", encoding="utf-8")

    class GrowingRunner:
        def run(self, argv: list[str], **_: object) -> object:
            calls.append(argv)
            if argv[3] == "check":
                for path in growing:
                    path.write_text(
                        path.read_text(encoding="utf-8") + "x = 1\n",
                        encoding="utf-8",
                    )
            return object()

    monkeypatch.setattr(transforms, "CommandRunner", GrowingRunner)

    with pytest.raises(
        TransformError,
        match=(
            r"^Transformation 'ruff' ruff_format failed: COM812 fixes and formatting "
            r"still changed module\.py, other\.py after 4 rounds$"
        ),
    ):
        apply_transforms(
            tmp_path,
            (Transform(id="ruff", type="ruff_format", path="."),),
        )
    assert [argv[3] for argv in calls] == ["format", *["check", "format"] * 4]


def test_strip_block_if_else_uncomments_each_comment_form(tmp_path: Path):
    path = tmp_path / "config.py"
    path.write_text(
        "# copybarista:if internal\n"
        "x = 1\n"
        "# copybarista:else\n"
        "# y = 2\n"
        "#z = 3\n"
        "w = 4\n"
        "# copybarista:endif\n",
        encoding="utf-8",
    )

    apply_transforms(tmp_path, (_if_else("config.py"),))

    assert path.read_text(encoding="utf-8") == "y = 2\nz = 3\nw = 4\n"


def test_strip_block_if_else_names_a_block_with_no_end(tmp_path: Path):
    (tmp_path / "config.py").write_text(
        "# copybarista:if internal\nx = 1\n# copybarista:else\n# y = 2\n",
        encoding="utf-8",
    )

    with pytest.raises(TransformError, match="did not find end marker"):
        apply_transforms(tmp_path, (_if_else("config.py"),))


def test_uncomment_block_strips_a_bare_hash_too(tmp_path: Path):
    path = tmp_path / "setup.cfg"
    path.write_text(
        "# copybarista:external:start\n#a = 1\n# b = 2\n# copybarista:external:end\n",
        encoding="utf-8",
    )

    apply_transforms(
        tmp_path,
        (
            Transform(
                id="u",
                type="uncomment",
                path="setup.cfg",
                start="# copybarista:external:start",
                end="# copybarista:external:end",
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "a = 1\nb = 2\n"


@pytest.mark.parametrize("globstar", [None, "zero_or_more", "one_or_more"])
def test_transform_batch_applies_its_globstar_to_root_and_nested_files(
    tmp_path: Path,
    globstar: Globstar | None,
):
    (tmp_path / "pkg").mkdir()
    root_file = tmp_path / "m.py"
    nested_file = tmp_path / "pkg" / "m.py"
    root_file.write_text("old\n", encoding="utf-8")
    nested_file.write_text("old\n", encoding="utf-8")
    transform = Transform(
        id="rename",
        type="replace",
        path="**/m.py",
        before="old",
        after="new",
    )

    if globstar is None:
        (report,) = apply_transforms(tmp_path, (transform,))
    else:
        (report,) = apply_transforms(tmp_path, (transform,), globstar=globstar)

    assert nested_file.read_text(encoding="utf-8") == "new\n"
    if globstar == "zero_or_more":
        assert root_file.read_text(encoding="utf-8") == "new\n"
        assert (report.changed, report.count) == (2, 2)
        assert [file.destination for file in report.files] == ["m.py", "pkg/m.py"]
    else:
        assert root_file.read_text(encoding="utf-8") == "old\n"
        assert (report.changed, report.count) == (1, 1)
        assert [file.destination for file in report.files] == ["pkg/m.py"]


def test_a_transform_after_a_replace_run_gets_the_batch_globstar(tmp_path: Path):
    """The transforms after a run of replaces still run, under the same ``**``."""
    root_file = tmp_path / "m.py"
    root_file.write_text("old\ndrop  # INT\n", encoding="utf-8")

    replaced, stripped = apply_transforms(
        tmp_path,
        (
            Transform(
                id="r",
                type="replace",
                path="**/m.py",
                before="old",
                after="new",
            ),
            Transform(id="i", type="internal_lines", path="**/m.py", start="# INT"),
        ),
        globstar="zero_or_more",
    )

    assert root_file.read_text(encoding="utf-8") == "new\n"
    assert (replaced.count, stripped.count) == (1, 1)


def test_transform_after_move_matches_the_new_destination(tmp_path: Path):
    (tmp_path / "old.py").write_text("old old\n", encoding="utf-8")

    moved, replaced = apply_transforms(
        tmp_path,
        (
            Transform(id="move", type="move", path="old.py", destination="pkg/new.py"),
            Transform(
                id="replace",
                type="replace",
                path="pkg/new.py",
                before="old",
                after="new",
            ),
        ),
    )

    assert not (tmp_path / "old.py").exists()
    assert (tmp_path / "pkg" / "new.py").read_text(encoding="utf-8") == "new new\n"
    assert (moved.changed, moved.count) == (1, 1)
    assert moved.files == (
        TransformFileReport(source="old.py", destination="pkg/new.py", count=1),
    )
    assert (replaced.changed, replaced.count) == (1, 2)
    assert replaced.files == (
        TransformFileReport(source="pkg/new.py", destination="pkg/new.py", count=2),
    )


@pytest.mark.parametrize(
    ("marker", "line", "removed"),
    [
        ("M", "M M:x", True),
        ("M", "M:x M M:y", True),
        (":", "::", True),
        ("M", "M:extended", False),
    ],
)
def test_internal_line_search_checks_every_marker_occurrence(
    tmp_path: Path,
    marker: str,
    line: str,
    removed: bool,
):
    source = f"keep\n{line}\ntail\n"
    path = tmp_path / "m.py"
    path.write_text(source, encoding="utf-8")

    (report,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="inline",
                type="internal_lines",
                path="m.py",
                start=marker,
                required=False,
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == ("keep\ntail\n" if removed else source)
    assert (report.changed, report.count) == (int(removed), int(removed))
    assert report.files == (
        (TransformFileReport(source="m.py", destination="m.py", count=1),)
        if removed
        else ()
    )


def test_internal_regions_use_the_total_kept_prefix_length():
    prefix = "alpha\nlonger kept line\n"
    hidden = "hidden # INT\n"
    source = prefix + hidden + "omega\n"
    transform = Transform(
        id="internal",
        type="internal_lines",
        path="m.py",
        start="# INT",
    )

    exported, regions = strip_source_regions(source, transform)

    assert exported == prefix + "omega\n"
    assert regions == ((len(prefix), hidden),)
    assert exported[: len(prefix)] + hidden + exported[len(prefix) :] == source


def test_noninclusive_regions_skip_each_retained_end_marker():
    transform = Transform(
        id="strip",
        type="strip_block",
        path="m.py",
        start="S",
        end="E",
        inclusive=False,
    )
    source = "SxE\nSyE"

    exported, regions = strip_source_regions(source, transform)

    assert exported == "E\nE"
    assert regions == ((0, "Sx"), (2, "Sy"))
    reconstructed = exported
    for offset, removed in reversed(regions):
        reconstructed = reconstructed[:offset] + removed + reconstructed[offset:]
    assert reconstructed == source


def test_regions_reject_a_nested_start_before_a_later_complete_block(tmp_path: Path):
    source = "SnestedSxE\nSyE"
    transform = Transform(
        id="strip",
        type="strip_block",
        path="m.py",
        start="S",
        end="E",
    )
    path = tmp_path / "m.py"
    path.write_text(source, encoding="utf-8")

    with pytest.raises(TransformError):
        strip_source_regions(source, transform)
    with pytest.raises(TransformError):
        apply_transforms(tmp_path, (transform,))

    assert path.read_text(encoding="utf-8") == source


@pytest.mark.parametrize(
    ("source", "exported"),
    [
        ("head\nkeep\n  SxE\n  tail\n", "head\nkeep\n  tail\n"),
        ("SxE\nnext\n", "\nnext\n"),
        ("prefixSxE\nnext\n", "prefix\nnext\n"),
        ("head\nSxE\n  tail\n", "head\n  tail\n"),
        ("head\nSxE\nXXtail\n", "head\nXXtail\n"),
    ],
)
def test_inclusive_regions_preserve_the_kept_boundary_text(
    tmp_path: Path,
    source: str,
    exported: str,
):
    transform = Transform(
        id="strip",
        type="strip_block",
        path="m.py",
        start="S",
        end="E",
    )
    path = tmp_path / "m.py"
    path.write_text(source, encoding="utf-8")

    (report,) = apply_transforms(tmp_path, (transform,))
    region_export, regions = strip_source_regions(source, transform)

    assert path.read_text(encoding="utf-8") == exported
    assert region_export == exported
    assert (report.changed, report.count) == (1, 1)
    assert report.files == (
        TransformFileReport(source="m.py", destination="m.py", count=1),
    )
    reconstructed = region_export
    for offset, removed in reversed(regions):
        reconstructed = reconstructed[:offset] + removed + reconstructed[offset:]
    assert reconstructed == source


@pytest.mark.parametrize("first_is_symlink", [False, True])
@pytest.mark.parametrize(
    ("transform", "source", "exported", "count"),
    [
        (
            Transform(id="r", type="replace", path="*.py", before="old", after="new"),
            "old old\n",
            "new new\n",
            2,
        ),
        (
            Transform(id="s", type="strip_block", path="*.py", start="# S", end="# E"),
            "keep\n# S\nhidden\n# E\nlast\n",
            "keep\nlast\n",
            1,
        ),
        (
            Transform(id="i", type="internal_lines", path="*.py", start="# S"),
            "keep\nhidden # S\nlast\n",
            "keep\nlast\n",
            1,
        ),
        (
            Transform(id="u", type="uncomment", path="*.py", start="# U"),
            "keep\n# public # U\nlast\n",
            "keep\npublic\nlast\n",
            1,
        ),
    ],
)
def test_text_transforms_continue_past_an_earlier_unchanged_entry(
    tmp_path: Path,
    *,
    first_is_symlink: bool,
    transform: Transform,
    source: str,
    exported: str,
    count: int,
):
    first = tmp_path / "a.py"
    target = tmp_path / "target.txt"
    target.write_text(source, encoding="utf-8")
    if first_is_symlink:
        first.symlink_to(target)
    else:
        first.write_text("unchanged\n", encoding="utf-8")
    last = tmp_path / "z.py"
    last.write_text(source, encoding="utf-8")

    (report,) = apply_transforms(
        tmp_path,
        (transform,),
        files=(_entry(source="project/z.py", destination="z.py"),),
    )

    assert first.is_symlink() == first_is_symlink
    assert first.read_text(encoding="utf-8") == (
        source if first_is_symlink else "unchanged\n"
    )
    assert target.read_text(encoding="utf-8") == source
    assert last.read_text(encoding="utf-8") == exported
    assert (report.changed, report.count) == (1, count)
    assert report.files == (
        TransformFileReport(source="project/z.py", destination="z.py", count=count),
    )


def test_replace_expands_configured_regex_groups(tmp_path: Path):
    path = tmp_path / "m.py"
    path.write_text("old old\n", encoding="utf-8")

    (report,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="capture",
                type="replace",
                path="m.py",
                before="${name}",
                after="new_${name}",
                regex_groups=(("name", "old"),),
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "new_old new_old\n"
    assert (report.changed, report.count) == (1, 2)
    assert report.files == (
        TransformFileReport(source="m.py", destination="m.py", count=2),
    )


def test_optional_identical_replacement_reports_no_change(tmp_path: Path):
    path = tmp_path / "m.py"
    path.write_text("same same\n", encoding="utf-8")

    (report,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="identity",
                type="replace",
                path="m.py",
                before="same",
                after="same",
                required=False,
            ),
        ),
    )

    assert path.read_text(encoding="utf-8") == "same same\n"
    assert (report.changed, report.count, report.files) == (0, 0, ())


def test_required_identical_replacement_rejects_a_matched_no_op(tmp_path: Path):
    path = tmp_path / "m.py"
    path.write_text("same same\n", encoding="utf-8")

    with pytest.raises(TransformError):
        apply_transforms(
            tmp_path,
            (
                Transform(
                    id="identity",
                    type="replace",
                    path="m.py",
                    before="same",
                    after="same",
                ),
            ),
        )

    assert path.read_text(encoding="utf-8") == "same same\n"


@pytest.mark.parametrize(
    ("transform", "source", "exported"),
    [
        (
            Transform(id="s", type="strip_block", path="*.py", start="# S", end="# E"),
            "keep\n# S\nhidden\n# E\nlast\n",
            "keep\nlast\n",
        ),
        (
            Transform(id="u", type="uncomment", path="*.py", start="# U"),
            "keep\n# public # U\nlast\n",
            "keep\npublic\nlast\n",
        ),
    ],
)
def test_strip_and_uncomment_aggregate_distinct_file_counts(
    tmp_path: Path,
    transform: Transform,
    source: str,
    exported: str,
):
    (tmp_path / "a.py").write_text(source * 2, encoding="utf-8")
    (tmp_path / "b.py").write_text(source, encoding="utf-8")

    (report,) = apply_transforms(
        tmp_path,
        (transform,),
        files=(_entry(source="project/a.py", destination="a.py"),),
    )

    assert (tmp_path / "a.py").read_text(encoding="utf-8") == exported * 2
    assert (tmp_path / "b.py").read_text(encoding="utf-8") == exported
    assert (report.changed, report.count) == (2, 3)
    assert report.files == (
        TransformFileReport(source="project/a.py", destination="a.py", count=2),
        TransformFileReport(source="b.py", destination="b.py", count=1),
    )


def test_move_builds_nested_parents_and_reports_mapped_and_unmapped_files(
    tmp_path: Path,
):
    (tmp_path / "old" / "sub").mkdir(parents=True)
    (tmp_path / "old" / "a.txt").write_text("first\n", encoding="utf-8")
    (tmp_path / "old" / "sub" / "b.txt").write_text("second\n", encoding="utf-8")

    (report,) = apply_transforms(
        tmp_path,
        (Transform(id="move", type="move", path="old", destination="new/nested/pkg"),),
        files=(_entry(source="project/a.txt", destination="old/a.txt"),),
    )

    assert not (tmp_path / "old").exists()
    assert (tmp_path / "new/nested/pkg/a.txt").read_text(encoding="utf-8") == "first\n"
    assert (tmp_path / "new/nested/pkg/sub/b.txt").read_text(
        encoding="utf-8",
    ) == "second\n"
    assert (report.changed, report.count) == (2, 2)
    assert report.files == (
        TransformFileReport(
            source="project/a.txt",
            destination="new/nested/pkg/a.txt",
            count=1,
        ),
        TransformFileReport(
            source="old/sub/b.txt",
            destination="new/nested/pkg/sub/b.txt",
            count=1,
        ),
    )


def test_text_transform_reports_sort_by_path_segments(tmp_path: Path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "m.py").write_text("old\n", encoding="utf-8")
    (tmp_path / "a-m.py").write_text("old\n", encoding="utf-8")

    (report,) = apply_transforms(
        tmp_path,
        (
            Transform(
                id="replace",
                type="replace",
                path="**",
                before="old",
                after="new",
            ),
        ),
    )

    assert (tmp_path / "a" / "m.py").read_text(encoding="utf-8") == "new\n"
    assert (tmp_path / "a-m.py").read_text(encoding="utf-8") == "new\n"
    assert (report.changed, report.count) == (2, 2)
    assert report.files == (
        TransformFileReport(source="a/m.py", destination="a/m.py", count=1),
        TransformFileReport(source="a-m.py", destination="a-m.py", count=1),
    )


@pytest.mark.parametrize(
    ("source", "exported", "count"),
    [
        (
            (
                "# copybarista:if internal\nhidden\n# copybarista:else\n# public\n"
                "# copybarista:endif"
            ),
            "public",
            1,
        ),
        (
            (
                "# copybarista:if internal\n# copybarista:else\n# public\n"
                "# copybarista:endif\n"
            ),
            "public\n",
            1,
        ),
        (
            (
                "prefix\n# copybarista:if internal\none\n# copybarista:else\n# first\n"
                "# copybarista:endif\nmiddle\n# copybarista:if internal\ntwo\n"
                "# copybarista:else\n# second\n# copybarista:endif\ntail"
            ),
            "prefix\nfirst\nmiddle\nsecond\ntail",
            2,
        ),
    ],
)
def test_else_blocks_complete_and_keep_each_public_branch(
    tmp_path: Path,
    source: str,
    exported: str,
    count: int,
):
    transform = _if_else("config.py")
    path = tmp_path / "config.py"
    path.write_text(source, encoding="utf-8")

    (report,) = apply_transforms(tmp_path, (transform,))

    assert path.read_text(encoding="utf-8") == exported
    assert strip_source_text(source, transform) == exported
    assert (report.changed, report.count) == (1, count)
    assert report.files == (
        TransformFileReport(source="config.py", destination="config.py", count=count),
    )


def test_inline_uncomment_completes_between_ordinary_lines(tmp_path: Path):
    source = "prefix\n# first # U\nmiddle\n# second # U\ntail"
    exported = "prefix\nfirst\nmiddle\nsecond\ntail"
    transform = Transform(id="inline", type="uncomment", path="m.py", start="# U")
    path = tmp_path / "m.py"
    path.write_text(source, encoding="utf-8")

    (report,) = apply_transforms(tmp_path, (transform,))

    assert path.read_text(encoding="utf-8") == exported
    assert uncomment_source_text(source, transform) == (exported, 2)
    assert (report.changed, report.count) == (1, 2)
    assert report.files == (
        TransformFileReport(source="m.py", destination="m.py", count=2),
    )


def test_real_ruff_cleans_and_formats_only_the_stage_from_another_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = tmp_path / "stage"
    outside = tmp_path / "outside"
    source = "import os\nvalue= [1,2]\n"
    for root in (stage, outside):
        (root / "pkg" / "a").mkdir(parents=True)
        (root / "ruff.toml").write_text('[lint]\nselect = ["F401"]\n', encoding="utf-8")
        (root / "pkg" / "a" / "m.py").write_text(source, encoding="utf-8")
        (root / "pkg" / "a-m.py").write_text(source, encoding="utf-8")
    (stage / "pkg" / "clean.py").write_text("value = 3\n", encoding="utf-8")
    monkeypatch.chdir(outside)

    (report,) = apply_transforms(
        stage,
        (Transform(id="ruff", type="ruff_format", path="pkg"),),
        files=(_entry(source="project/m.py", destination="pkg/a/m.py"),),
    )

    assert (stage / "pkg" / "a" / "m.py").read_text(encoding="utf-8") == (
        "value = [1, 2]\n"
    )
    assert (stage / "pkg" / "a-m.py").read_text(encoding="utf-8") == (
        "value = [1, 2]\n"
    )
    assert (stage / "pkg" / "clean.py").read_text(encoding="utf-8") == "value = 3\n"
    assert (outside / "pkg" / "a" / "m.py").read_text(encoding="utf-8") == source
    assert (outside / "pkg" / "a-m.py").read_text(encoding="utf-8") == source
    assert report == TransformReport(
        id="ruff",
        type="ruff_format",
        path="pkg",
        changed=2,
        count=2,
        files=(
            TransformFileReport(
                source="project/m.py",
                destination="pkg/a/m.py",
                count=1,
            ),
            TransformFileReport(source="pkg/a-m.py", destination="pkg/a-m.py", count=1),
        ),
    )


def test_real_ruff_export_wraps_by_width_not_by_trailing_comma(tmp_path: Path) -> None:
    """A wrap the source keeps only for its trailing comma does not ship.

    An import re-wraps a public line that a longer source name pushes past the
    width; ruff's magic trailing comma would keep it wrapped on every export.
    """
    flat = "from pub.m import alpha, beta\n\nVALUE = (alpha, beta)\n"
    long = (
        "RESULT = combine(\n"
        "    first_argument_name,\n"
        "    second_argument_name,\n"
        "    third_argument_name,\n"
        "    fourth_argument,\n"
        ")\n"
    )
    (tmp_path / "wrapped.py").write_text(
        "from pub.m import (\n    alpha,\n    beta,\n)\n\nVALUE = (alpha, beta)\n",
        encoding="utf-8",
    )
    (tmp_path / "flat.py").write_text(flat, encoding="utf-8")
    (tmp_path / "long.py").write_text(long.replace(",\n)", "\n)"), encoding="utf-8")

    apply_transforms(tmp_path, (Transform(id="ruff", type="ruff_format", path="."),))

    assert (tmp_path / "wrapped.py").read_text(encoding="utf-8") == flat
    assert (tmp_path / "flat.py").read_text(encoding="utf-8") == flat
    assert (tmp_path / "long.py").read_text(encoding="utf-8") == long
    # Plain ruff format, as a public checkout runs it, leaves the export alone.
    check = subprocess.run(
        [sys.executable, "-m", "ruff", "format", "--check", "--no-cache", "."],
        cwd=tmp_path,
        check=False,
        capture_output=True,
    )
    assert check.returncode == 0, check.stdout


def test_real_ruff_export_is_a_fixed_point_of_the_trailing_comma_rule(
    tmp_path: Path,
) -> None:
    """A comma COM812 adds can push its line past the width, and ruff wraps it again.

    Wrapped inside, the bracket that line opens needs a comma of its own; a public
    checkout's ``ruff check`` rejected each line the export left without one.
    """
    source = (
        "def f() -> None:\n"
        "    def g() -> None:\n"
        "        stored = _Stored(\n"
        "            parts={\n"
        '                0: (f"{uuid4().hex}.jsonl", "sagent", [_model(_PLAN), _model(_SOL)]),\n'
        "            },\n"
        "        )\n"
    )
    (tmp_path / "m.py").write_text(source, encoding="utf-8")

    apply_transforms(tmp_path, (Transform(id="ruff", type="ruff_format", path="."),))

    assert (tmp_path / "m.py").read_text(encoding="utf-8") == source
    lint = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--select",
            "COM812",
            "--no-cache",
            ".",
        ],
        cwd=tmp_path,
        check=False,
        capture_output=True,
    )
    assert lint.returncode == 0, lint.stdout


@pytest.mark.parametrize("target", ["pkg", "pkg/deep/m.py"])
def test_ruff_format_reports_nested_files_under_a_relative_stage_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    stage = tmp_path / "work" / "stage"
    (stage / "pkg" / "deep").mkdir(parents=True)
    module = stage / "pkg" / "deep" / "m.py"
    module.write_text("import os\nvalue= [1,2]\n", encoding="utf-8")
    monkeypatch.setattr(
        transforms,
        "CommandRunner",
        partial(_Rewriter, path=module, text="value = [1, 2]\n", keep_mtime=False),
    )
    monkeypatch.chdir(tmp_path)

    (report,) = apply_transforms(
        stage.relative_to(tmp_path),
        (Transform(id="ruff-relative", type="ruff_format", path=target),),
        files=(_entry(source="project/deep/m.py", destination="pkg/deep/m.py"),),
    )

    assert module.read_text(encoding="utf-8") == "value = [1, 2]\n"
    assert report == TransformReport(
        id="ruff-relative",
        type="ruff_format",
        path=target,
        changed=1,
        count=1,
        files=(
            TransformFileReport(
                source="project/deep/m.py",
                destination="pkg/deep/m.py",
                count=1,
            ),
        ),
    )


def _if_else(path: str) -> Transform:
    return Transform(
        id="conditional",
        type="strip_block",
        path=path,
        start="# copybarista:if internal",
        end="# copybarista:endif",
        else_marker="# copybarista:else",
    )


def _entry(source: str, destination: str) -> ManifestEntry:
    return ManifestEntry(source=source, destination=destination, size=0, sha256="")


if __name__ == "__main__":
    from copybarista.lib.testing.runner import test_main

    test_main(__file__)
