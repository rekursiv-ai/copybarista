from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import re
import textwrap
import tomllib

from treekle import from_plain

import pytest

from copybarista import pyproject
from copybarista.config import FileSelection, load_config
from copybarista.delta_render import DeltaError, render
from copybarista.pyproject import (
    DeltaConflictError,
    PyprojectSource,
    pyproject_inputs,
    rendered_pyproject,
    same_render,
)


if TYPE_CHECKING:
    from pathlib import Path


def test_render_appends_entries_with_their_comments():
    base = _doc(
        """
        [t]
        a = [
            "x",
            # NEVER ADD MORE!
        ]
        """,
    )
    delta = _doc(
        """
        [t]
        "+a" = [
            # Extra.
            "y",  # Why y.
        ]
        """,
    )
    text = render(base, delta)
    assert _plain(text) == {"t": {"a": ["x", "y"]}}
    assert text.index("# NEVER ADD MORE!") < text.index("# Extra.")
    assert "# Why y." in text


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ('a = ["x"]\n', 'a = ["x", "y", "z"]\n'),
        ("a = []\n", 'a = ["y", "z"]\n'),
        ('a = [\n    "x",\n]\n', 'a = [\n    "x",\n    "y",\n    "z",\n]\n'),
        ('a = [\n    "x"\n]\n', 'a = [\n    "x",\n    "y",\n    "z",\n]\n'),
    ],
)
def test_render_appends_in_the_list_own_layout(base: str, expected: str):
    out = render(_doc(base), _doc('"+a" = ["y", "z"]\n'))
    assert out == expected


def test_render_deletes_a_table_the_delta_emptied():
    base = _doc("[a]\nx = 1\n\n[a.b]\ny = 2\n\n[c]\nz = 3\n")
    delta = _doc('[a]\n"!x" = true\n\n[a.b]\n"!y" = true\n')
    assert render(base, delta) == "[c]\nz = 3\n"


@pytest.mark.parametrize(
    ("base", "delta", "expected"),
    [
        ("[a]\nx = 1\n\n[b]\ny = 1\n", '"!a" = true\n', "[b]\ny = 1\n"),
        (
            "# Top.\n\n[a]\nx = 1\n\n[b]\ny = 1\n",
            '"!a" = true\n',
            "# Top.\n\n[b]\ny = 1\n",
        ),
        ("# Top.\n\n[a]\nx = 1\n", "# (clear)\n\n[a]\nx = 2\n", "[a]\nx = 2\n"),
        ("[a]\nx = 1\n\n# End.\n", "[a]\nx = 1\n# (clear)\n", "[a]\nx = 1\n"),
    ],
)
def test_render_keeps_blank_lines_only_between_things(
    base: str,
    delta: str,
    expected: str,
):
    assert render(_doc(base), _doc(delta)) == expected


def test_render_keeps_a_list_the_delta_emptied():
    out = render(_doc('a = ["x"]\n'), _doc('"-a" = ["x"]\n'))
    assert _plain(out) == {"a": []}


def test_render_adds_a_key_above_the_table_trailing_comments():
    base = _doc("[t]\na = 1\n# About the next table.\n\n[u]\nb = 2\n")
    out = render(base, _doc("[t]\n# Lead of c.\nc = 3\n"))
    assert out == (
        "[t]\na = 1\n# Lead of c.\nc = 3\n# About the next table.\n\n[u]\nb = 2\n"
    )


def test_render_replacing_a_key_keeps_the_comment_above_the_next_header():
    base = _doc("[t]\na = 1\n# About u.\n\n[u]\nb = 2\n")
    out = render(base, _doc("[t]\n# New lead.\na = 9\n"))
    assert out == "[t]\n# New lead.\na = 9\n# About u.\n\n[u]\nb = 2\n"


def test_render_deleting_a_key_keeps_comments_a_blank_line_separates():
    base = _doc("[t]\na = 1\n# Keep me.\n\n# About x.\nx = [1]\n\n[u]\nb = 2\n")
    text = render(base, _doc('[t]\n"!x" = true\n'))
    assert "# Keep me." in text
    assert "About x" not in text


def test_render_adds_a_key_above_trailing_comments_after_a_deleted_key():
    base = _doc("[t]\na = 1\nx = 2\n# About u.\n\n[u]\nb = 2\n")
    out = render(base, _doc('[t]\n"!x" = true\nc = 3\n'))
    assert out == "[t]\na = 1\nc = 3\n# About u.\n\n[u]\nb = 2\n"


def test_render_rejects_removing_from_an_absent_list():
    with pytest.raises(DeltaError, match="'b'"):
        render(_doc("a = 1\n"), _doc('"-b" = ["x"]\n'))


@pytest.mark.parametrize(
    ("base", "delta", "expected"),
    [
        ("# Only.\n", "# New.\n", "# New.\n"),
        ("# Only.\n", "# (clear)\n", ""),
        ("# Only.\n", "#\n", "#\n"),
        ("[t]\na = 1\n", '[t]\n"+b" = [1]\n', "[t]\na = 1\nb = [1]\n"),
    ],
)
def test_render_handles_documents_without_keys(base: str, delta: str, expected: str):
    assert render(_doc(base), _doc(delta)) == expected


@pytest.mark.parametrize(
    ("base", "expected"),
    [("a = [ ]\n", 'a = ["x"]\n'), ('a = [ "w" ]\n', 'a = [ "w", "x" ]\n')],
)
def test_render_appends_to_a_spaced_one_line_list(base: str, expected: str):
    assert render(_doc(base), _doc('"+a" = ["x"]\n')) == expected


def test_render_edits_both_parts_of_a_top_level_out_of_order_table():
    base = _doc("[p]\nn = 1\n\n[g]\nk = 1\n\n# About u.\n[p.u]\nh = 1\n")
    delta = _doc('#\n\n[p]\n# About n.\nn = 2\n\n[p.u]\n"!h" = true\ni = 3\n')
    out = render(base, delta)
    assert _plain(out) == {"p": {"n": 2, "u": {"i": 3}}, "g": {"k": 1}}
    assert "# About n.\nn = 2" in out


@pytest.mark.parametrize(
    ("base", "delta"),
    [
        ("[a]\nx = 1\n\n# About b.\n[b]\ny = 1\n", '"!a" = true\n'),
        (
            "[[i]]\nn = 1\n\n[[i]]\nn = 2\n\n# About b.\n[b]\ny = 1\n",
            '"-i" = [{n = 2}]\n',
        ),
        (
            "[t]\na = 1\n\n[t.u]\nc = 1\n\n# About b.\n[b]\ny = 1\n",
            '[t]\n"!u" = true\n',
        ),
    ],
)
def test_render_removing_a_table_keeps_the_next_header_comment(base: str, delta: str):
    assert "# About b.\n[b]" in render(_doc(base), _doc(delta))


_OWNED_BASE = """\
# Preamble.

# About a.
a = 1  # Trail a.

# About t.
[t]
# About x.
x = 1
w = 0
# Tail of t.

# About u.
[u]
y = 2

# About i.
[[i]]
n = 1

# About i2.
[[i]]
n = 2

# About tool.c.
[tool.c]
z = 3

# Footer.
"""

# Each delta, and the comments of ``_OWNED_BASE`` it owns: a key owns its lead and
# trailing remark, a table also everything inside it. Every other comment must
# survive the edit, wherever it sits.
_OWNED_EDITS: dict[str, tuple[str, frozenset[str]]] = {
    "delete-a": ('"!a" = true\n', frozenset({"# About a.", "# Trail a."})),
    "delete-t": (
        '"!t" = true\n',
        frozenset({"# About t.", "# About x.", "# Tail of t."}),
    ),
    "delete-t.x": ('[t]\n"!x" = true\n', frozenset({"# About x."})),
    "delete-t.w": ('[t]\n"!w" = true\n', frozenset()),
    "delete-u": ('"!u" = true\n', frozenset({"# About u."})),
    "delete-i": ('"!i" = true\n', frozenset({"# About i.", "# About i2."})),
    "remove-i1": ('"-i" = [{n = 1}]\n', frozenset({"# About i."})),
    "remove-i2": ('"-i" = [{n = 2}]\n', frozenset({"# About i2."})),
    "delete-tool": ('"!tool" = true\n', frozenset({"# About tool.c."})),
    "replace-a": ("a = 5\n", frozenset({"# Trail a."})),
    "replace-t.x": ("[t]\nx = 5\n", frozenset()),
    "add-t.v": ("[t]\nv = 1\n", frozenset()),
    "add-v": ("[v]\nk = 1\n", frozenset()),
    "add-tool.d": ("[tool.d]\nk = 1\n", frozenset()),
}


@pytest.mark.parametrize("name", list(_OWNED_EDITS))
def test_render_removes_only_the_comments_an_edit_owns(name: str):
    delta, owned = _OWNED_EDITS[name]
    out = render(_doc(_OWNED_BASE), _doc(delta))
    expected = [line for line in _comment_texts(_OWNED_BASE) if line not in owned]
    assert sorted(_comment_texts(out)) == sorted(expected)
    assert out.rstrip("\n").endswith("# Footer.")
    assert out.startswith("# Preamble.\n")


@pytest.mark.parametrize(
    "delta",
    ["[t]\nb = 2\n", "[t.u]\nc = 3\n", '[t]\n"+l" = [1]\n', "[t]\na = 9\n"],
)
def test_render_never_indents_a_key_under_a_commented_header(delta: str):
    base = _doc("# Top note.\n\n# About t, with spaces.\n[t]\na = 1\n")
    out = render(base, _doc(delta))
    assert not [line for line in out.splitlines() if line.startswith(" ")]


@pytest.mark.parametrize(
    "delta",
    ["[p.s]\nc = 1\n", "[p]\nm = 2\n", "[p]\nn = 2\n\n[p.s]\nc = 1\n"],
)
def test_render_keeps_the_preamble_out_of_a_split_first_table(delta: str):
    base = _doc(
        "# Never edit this.\n# Sync it with uv.\n\n[p]\nn = 1\n\n[g]\nk = 1\n\n[p.u]\nh = 1\n",
    )
    out = render(base, _doc(delta))
    assert out.startswith("# Never edit this.\n# Sync it with uv.\n\n[p]\n")
    assert not [line for line in out.splitlines() if line.startswith(" ")]


@pytest.mark.parametrize(
    "delta",
    ['"!b" = true\n', "b = {x = 2}\n", "[b]\nx = 2\n", '[b]\n"!x" = true\nz = 1\n'],
)
def test_render_keeps_a_section_comment_the_blank_lines_set_apart(delta: str):
    base = _doc("[a]\nk = 1\n\n[b]\nx = 1\n\n# About the rest.\n\n[t.h]\ny = 1\n")
    out = render(base, _doc(delta))
    assert "\n# About the rest.\n\n[t.h]" in out


def test_render_replaces_a_table_whole_when_the_delta_also_deletes_it():
    base = _doc("# About a.\n[a]\nx = 1\n\n[b]\nz = 3\n")
    delta = _doc('"!a" = true\n\n[a]\nk = 9\n')
    out = render(base, delta)
    assert out == "# About a.\n[a]\nk = 9\n\n[b]\nz = 3\n"


@pytest.mark.parametrize(
    ("delta", "message"),
    [
        ('[t]\n"!b" = true\n', r"deletes 't\.b',"),
        ('[t]\n"-b" = [1]\n', r"removes from 't\.b',"),
    ],
)
def test_render_names_the_missing_key_by_its_path(delta: str, message: str):
    with pytest.raises(DeltaError, match=message):
        render(_doc("[t]\na = 1\n"), _doc(delta))


def test_render_is_stable_across_layers():
    base = _doc("# Top note.\n# More.\n\n[t]\na = 1\n\n# About u.\n[u]\nb = 2\n")
    once = render(base, _doc("[t]\na = 2\n"))
    twice = render(once, _doc("[u]\nb = 3\n"))
    assert twice == ("# Top note.\n# More.\n\n[t]\na = 2\n\n# About u.\n[u]\nb = 3\n")


def test_render_appends_to_a_list_with_no_closing_line():
    out = render("a = []", _doc('"+a" = ["x", "y"]\n'))
    assert out == 'a = ["x", "y"]'


def test_fold_reports_malformed_public_toml_as_a_delta_error():
    source = PyprojectSource(shared="", project="a = 1\n")
    with pytest.raises(DeltaError, match=r"^Cannot parse the public pyproject\.toml: "):
        source.fold("a = [\n")


def test_render_appends_to_a_missing_list():
    out = render(_doc("[t]\n"), _doc('[t]\n"+a" = ["x"]\n'))
    assert _plain(out) == {"t": {"a": ["x"]}}


def test_render_removes_entries_and_the_comment_only_they_used():
    base = _doc(
        """
        deps = [
            # torch
            "torch",
            "torchao",
            # jax
            "jax",
            # NEVER ADD MORE!
        ]
        """,
    )
    text = render(base, _doc('"-deps" = ["jax", "torch"]\n'))
    assert _plain(text) == {"deps": ["torchao"]}
    assert "# torch" in text
    assert "# jax" not in text
    assert "# NEVER ADD MORE!" in text


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        (
            'a = [\n    # Lead.\n    "x",\n    # Other.\n    "y",\n]\n',
            'a = [\n    # Other.\n    "y",\n]\n',
        ),
        (
            'a = [\n    # Group.\n    "x",\n    "y",\n]\n',
            'a = [\n    # Group.\n    "y",\n]\n',
        ),
        ('a = [\n    "x",\n    "y",\n]\n', 'a = [\n    "y",\n]\n'),
        ('a = ["x", "y"]\n', 'a = ["y"]\n'),
    ],
)
def test_render_removes_the_first_entry_and_its_lead(base: str, expected: str):
    assert render(_doc(base), _doc('"-a" = ["x"]\n')) == expected


def test_render_star_removes_keys_tables_and_their_leading_comments():
    base = _doc(
        """
        [tool]
        keep = 1
        # About drop.
        drop = 2

        [tool.houselint]
        select = "ALL"
        """,
    )
    delta = _doc('[tool]\n"!drop" = true\n"!houselint" = true\n')
    text = render(base, delta)
    assert _plain(text) == {"tool": {"keep": 1}}
    assert "About drop" not in text


def test_render_replaces_values_and_merges_tables():
    base = _doc(
        """
        [tool.ruff]
        line-length = 88
        exclude = ["a", "b"]

        [tool.ruff.lint]
        select = ["ALL"]
        """,
    )
    delta = _doc(
        """
        [tool.ruff]
        exclude = ["c"]

        [tool.ruff.lint]
        fixable = ["F"]

        [tool.ty]
        all = "warn"
        """,
    )
    assert _plain(render(base, delta)) == {
        "tool": {
            "ruff": {
                "line-length": 88,
                "exclude": ["c"],
                "lint": {"select": ["ALL"], "fixable": ["F"]},
            },
            "ty": {"all": "warn"},
        },
    }


def test_render_replaces_a_value_together_with_its_leading_comment():
    base = _doc(
        """
        [t]
        # Private reason naming the monorepo.
        regex = "a"
        # Kept.
        other = 1
        """,
    )
    delta = _doc('[t]\n# Public reason.\nregex = "b"\n')
    text = render(base, delta)
    assert _plain(text) == {"t": {"regex": "b", "other": 1}}
    assert "Private reason" not in text
    assert text.index("# Public reason.") < text.index('regex = "b"')
    assert "# Kept." in text


def test_render_edits_an_out_of_order_table():
    base = _doc(
        """
        [project]
        name = "loop"

        [groups]
        g = 1

        [project.urls]
        Home = "h"
        """,
    )
    delta = _doc('[project]\nname = "pkg"\n"!urls" = true\n')
    assert _plain(render(base, delta)) == {
        "project": {"name": "pkg"},
        "groups": {"g": 1},
    }


def test_render_appends_and_removes_tables_in_an_array():
    base = _doc(
        """
        [[tool.uv.index]]
        name = "cpu"

        [[tool.uv.index]]
        url = "https://pypi.together.ai/"
        """,
    )
    delta = _doc(
        """
        [tool.uv]
        "-index" = [{url = "https://pypi.together.ai/"}]
        "+index" = [{name = "cu128"}]
        """,
    )
    assert _plain(render(base, delta)) == {
        "tool": {"uv": {"index": [{"name": "cpu"}, {"name": "cu128"}]}},
    }


def test_render_rejects_removing_an_absent_entry():
    # Named as the delta spells it.
    with pytest.raises(DeltaError, match="removes \"z\" from 'a'"):
        render(_doc('a = ["x"]\n'), _doc('"-a" = ["z"]\n'))


def test_render_rejects_removing_an_absent_key():
    with pytest.raises(DeltaError, match="'b'"):
        render(_doc("a = 1\n"), _doc('"!b" = true\n'))


@pytest.mark.parametrize(
    ("base", "public"),
    [('[t]\n"a.b" = 1\n', '[t]\n"a.b" = 2\n'), ("[t]\na = 1\n", "[t]\na = 1\nb = 2\n")],
)
def test_fold_reproduces_the_public_file_byte_for_byte(base: str, public: str):
    source = PyprojectSource(shared="", project=base)
    assert source.fold(public).render() == public


def test_fold_rejects_a_delta_whose_render_loses_a_value(
    monkeypatch: pytest.MonkeyPatch,
):
    """The project file is all that is stored, so a fold must never ship a lost value."""
    source = PyprojectSource(shared="", project="[t]\na = 1\n")
    exact = render

    def lossy(base: str, delta: str) -> str:
        return exact(base, delta).replace("b = 2\n", "")

    monkeypatch.setattr(pyproject, "render", lossy)  # Fold's own render call.
    with pytest.raises(
        DeltaError,
        match=(
            r"^The folded project file does not reproduce the public pyproject\.toml; "
            r"first difference at line 3: public 'b = 2', render end of file$"
        ),
    ):
        source.fold("[t]\na = 1\nb = 2\n")


@pytest.mark.parametrize(
    ("base", "public"),
    [
        (
            "[t]\n# About a.\na = 1\nb = 1\n",
            "# New top.\n\n[t]\n# About a.\na = 2\nb = 1\n",
        ),
        ("[t]\n# About a.\na = 1\nb = 1\n", "[t]\n# Edited.\na = 2\nb = 1\n"),
        ("[t]\n# About a.\na = 1\nb = 1\n", "[t]\n# About a.\na = 2  # Why.\nb = 1\n"),
        ("[t]\n# About a.\na = 1\nb = 1\n", "[t]  # Why.\n# About a.\na = 2\nb = 1\n"),
        ("[t]\n# About a.\na = 1\nb = 1\n", "[t]\na = 2\nb = 1\n"),
        ("[t]\n# About a.\na = 1\nb = 1\n", "[t]\n\n# About a.\na = 2\nb = 1\n"),
        # Moved: the comment now explains another key.
        ("[t]\n# About a.\na = 1\nb = 1\n", "[t]\na = 1\n# About a.\nb = 1\n"),
        ("[t]\n# A.\na = 1\n# B.\nb = 1\n", "[t]\n# B.\na = 1\n# A.\nb = 1\n"),
        ("[t]\n# About a.\na = 1\nb = 1\n", "[t]\n# About a.\nn = 0\na = 1\nb = 1\n"),
        (
            "d = [\n    # D.\n    1,\n    2,\n]\n",
            "d = [\n    1,\n    # D.\n    2,\n]\n",
        ),
        # Left behind by a delete, the comment now explains the next key.
        ("[t]\n# About a.\na = 1\nb = 1\n", "[t]\n# About a.\nb = 1\n"),
        # A value edit that drops or rewrites the comment beside the value.
        ("[t]\na = 1  # Why.\n", "[t]\na = 2\n"),
        ("[t]\na = 1  # Why.\n", "[t]\na = 2  # Else.\n"),
        ('d = [\n    # T.\n    "t>=1",\n]\n', 'd = [\n    "t>=2",\n]\n'),
        ("[t]\na = 1\n", "[t]\na = 1\nb = 2  # Why.\n"),
        # Layout alone: a blank line or an indent no value edit needs.
        ("[t]\na = 1\nb = 1\n", "[t]\na = 1\n\nb = 1\n"),
        ("[t]\na = 1\n\n[u]\nb = 1\n", "[t]\na = 1\n[u]\nb = 1\n"),
        ("[t]\na = 1\nb = 1\n", "[t]\n  a = 1\nb = 1\n"),
    ],
)
def test_fold_rejects_a_public_comment_or_layout_edit(base: str, public: str):
    """Comments come from the monorepo; a public edit to one is sent back there."""
    source = PyprojectSource(shared="", project=base)
    with pytest.raises(DeltaError, match="no value edit explains"):
        source.fold(public)


@pytest.mark.parametrize(
    ("base", "public"),
    [
        ("[t]\n# About a.\na = 1\nb = 1\n", "[t]\n# About a.\na = 2\nb = 1\n"),
        ("[t]\n# About a.\na = 1\nb = 1\n", "[t]\n# About a.\na = 1\nb = 1\nc = 3\n"),
        # The comment beside a value stays with it.
        ("[t]\na = 1  # Why.\nb = 1\n", "[t]\na = 2  # Why.\nb = 1\n"),
        (
            'd = [\n    # T.\n    "t>=1",\n    "x",\n]\n',
            'd = [\n    # T.\n    "t>=2",\n    "x",\n]\n',
        ),
        (
            'd = [\n    "a",\n    # C.\n    "c",\n]\n',
            'd = [\n    "a",\n    # C.\n    "c",\n    "b",\n]\n',
        ),
        # A deleted key takes the comment lines it owns.
        ("[t]\n# About a.\na = 1\nb = 1\n", "[t]\nb = 1\n"),
        ("[t]\na = 1  # Why.\nb = 1\n", "[t]\nb = 1\n"),
        ("[t]\nx = 0\n\n# About a.\na = 1\nb = 1\n", "[t]\nx = 0\n\nb = 1\n"),
        (
            'd = [\n    # D.\n    "x",\n    # E.\n    "y",\n]\n',
            'd = [\n    # E.\n    "y",\n]\n',
        ),
        # A table comes and goes with the blank line that sets it apart.
        ("[t]\na = 1\n", "[t]\na = 1\n\n[u]\nb = 1\n"),
        ("[t]\na = 1\n\n# About u.\n[u]\nb = 1\n", "[t]\na = 1\n"),
        ("[t]\na = 1\n\n[u]\nb = 1\n\n[v]\nc = 1\n", "[t]\na = 1\n\n[v]\nc = 1\n"),
        # The list's other comments stay where an entry comes or goes.
        (
            'd = [\n    "a",\n    # B.\n    "b",\n    "c",\n    # End.\n]\n',
            'd = [\n    "a",\n    # B.\n    "b",\n    # End.\n]\n',
        ),
        (
            'd = [\n    # A.\n    "a",\n    # End.\n]\n',
            'd = [\n    # A.\n    "a",\n    # End.\n    "z",\n]\n',
        ),
        ('d = [\n    "a",  # Why.\n    # End.\n]\n', "d = [\n    # End.\n]\n"),
        # An emptied table keeps its header and the lines above it.
        (
            "[t]\na = 1\n\n[u]\nb = 1\n\n[v]\nc = 1\n",
            "[t]\na = 1\n\n[u]\n\n[v]\nc = 1\n",
        ),
        ("[t]\na = 1\n\n# U.\n[u]\nb = 1\n", "[t]\na = 1\n\n# U.\n[u]\n"),
    ],
)
def test_fold_accepts_a_value_edit_beside_the_base_comments(base: str, public: str):
    source = PyprojectSource(shared="", project=base)
    assert source.fold(public).render() == public


def test_fold_accepts_a_value_edit_spelled_by_hand():
    """Spacing within a line is spelling: the fold keeps the value, not the spaces."""
    source = PyprojectSource(shared="", project="[t]\n# About a.\na = 1\nb = 1\n")
    public = "[t]\n# About a.\na   =   2\nb = 1\n"
    assert same_render(source.fold(public).render(), public)


def test_fold_names_a_line_that_differs_only_in_indentation(
    monkeypatch: pytest.MonkeyPatch,
):
    source = PyprojectSource(shared="", project="[t]\na = 1\n")
    exact = render

    def indented(base: str, delta: str) -> str:
        return exact(base, delta).replace("b = 2\n", "  b = 2\n")

    monkeypatch.setattr(pyproject, "render", indented)
    with pytest.raises(DeltaError, match=r"line 3: public 'b = 2', render '  b = 2'"):
        source.fold("[t]\na = 1\nb = 2\n")


@pytest.mark.parametrize(
    ("public", "difference"),
    [
        # A line that differs only in spacing or its line break is spelling, so a later
        # one is named.
        (
            "[t]\nX=2\n\nb = 1  # Y. \n",
            r"line 4: public 'b = 1  # Y\. ', render 'b = 1'",
        ),
        (
            "[t]\nX  =  2\n\nb = 1  # X\n",
            r"line 4: public 'b = 1  # X', render 'b = 1'",
        ),
        ("[t]\nX=2\n\n\tb = 1\n", r"line 4: public '\\tb = 1', render 'b = 1'"),
        (
            "[t]\nX = 2\n\r\nb = 1  # Y\n",
            r"line 4: public 'b = 1  # Y', render 'b = 1'",
        ),
        # So is a blank line only one file has, when a line after it differs too.
        ("[t]\nX = 2\n\nb = 1\n\n# Y\n", r"line 6: public '# Y', render end of file"),
    ],
)
def test_fold_names_the_first_line_that_differs_past_spelling(
    public: str,
    difference: str,
):
    source = PyprojectSource(shared="", project="[t]\nX = 1\n\nb = 1\n")
    with pytest.raises(
        DeltaError,
        match=(
            r"^The public pyproject\.toml edits a comment, blank line, or indent that no "
            r"value edit explains; comments are maintained in the source repository, so "
            rf"propose that change there\. First difference at {difference}$"
        ),
    ):
        source.fold(public)


def test_fold_names_a_dropped_comment_past_the_blank_line_above_it():
    source = PyprojectSource(shared="a = 1\n\n# Y\n", project="")
    with pytest.raises(DeltaError, match=r"line 3: public end of file, render '# Y'$"):
        source.fold("a = 1\n")


def test_fold_names_a_blank_line_closing_the_public_file():
    source = PyprojectSource(shared="", project="[t]\na = 1\n")
    with pytest.raises(DeltaError, match=r"line 3: public '', render end of file$"):
        source.fold("[t]\na = 2\n\n")


def test_fold_names_a_line_that_differs_only_in_a_string_spaces(
    monkeypatch: pytest.MonkeyPatch,
):
    """Spacing that is not spelling, inside a string, is named when nothing else is."""
    source = PyprojectSource(shared="", project="[t]\na = 1\n")
    exact = render

    def squeezed(base: str, delta: str) -> str:
        return exact(base, delta).replace('"x y"', '"xy"')

    monkeypatch.setattr(pyproject, "render", squeezed)  # Fold's own render call.
    with pytest.raises(
        DeltaError,
        match=r"""line 2: public 'a = "x y"', render 'a = "xy"'""",
    ):
        source.fold('[t]\na = "x y"\n')


@pytest.mark.parametrize(
    ("current", "head", "expected"),
    [
        ("# New.\nb = 1\nc = 1\n", "b = 3\nc = 1\n", "# New.\nb = 3\nc = 1\n"),
        ("b = 1\nn = 0\nc = 1\n", "b = 3\nc = 1\n", "b = 3\nn = 0\nc = 1\n"),
        ("b = 1\nc = 2\n", "b = 3\nc = 1\n", "b = 3\nc = 2\n"),
        ("b = 3\nc = 1\n", "b = 3\nc = 1\n", "b = 3\nc = 1\n"),
        (
            "b = 1\nc = 1\n",
            "b = 1\nc = 1\n\n[t]\nk = 1\n",
            "b = 1\nc = 1\n\n[t]\nk = 1\n",
        ),
    ],
)
def test_merge_replays_the_public_edit_past_source_drift(
    current: str,
    head: str,
    expected: str,
):
    source = PyprojectSource(shared="", project=current)
    merged = source.merge(base="b = 1\nc = 1\n", head=head)
    assert merged.render() == expected


@pytest.mark.parametrize(
    ("base", "current"),
    [
        # The source changed a value with a comment at the end of its line.
        ("a = 1  # A.\nb = 1\n", "a = 2  # A.\nb = 1\n"),
        # The source changed only that comment.
        ("a = 1  # A.\nb = 1\n", "a = 1  # B.\nb = 1\n"),
        # The source changed an entry of a list holding a comment.
        (
            'w = [\n    # A.\n    "x",\n]\nb = 1\n',
            'w = [\n    # A.\n    "y",\n]\nb = 1\n',
        ),
    ],
)
def test_merge_keeps_source_drift_in_a_key_with_comments(base: str, current: str):
    source = PyprojectSource(shared="", project=current)
    merged = source.merge(base=base, head=base.replace("b = 1", "b = 9"))
    assert merged.render() == current.replace("b = 1", "b = 9")


def test_fold_takes_a_reorder_that_moves_each_comment_with_its_key():
    source = PyprojectSource(
        shared="",
        project="[t]\n# Why a.\na = 1\n# Why b.\nb = 2\n",
    )
    public = "[t]\n# Why b.\nb = 2\n# Why a.\na = 1\n"

    assert source.fold(public).render() == public


def test_fold_refuses_a_reorder_that_drops_the_comments():
    source = PyprojectSource(
        shared="",
        project="[t]\n# Why a.\na = 1\n# Why b.\nb = 2\n",
    )

    with pytest.raises(DeltaError, match="edits a comment"):
        source.fold("[t]\nb = 2\na = 1\n")


def test_fold_takes_a_requote_that_keeps_the_comment_beside_it():
    source = PyprojectSource(shared="", project='v = "3.12"  # Why.\n')
    public = "v = '3.12'  # Why.\n"

    assert source.fold(public).render() == public


def test_fold_refuses_a_requote_that_drops_the_comment_beside_it():
    """Quoting is spelling, but the comment comes from the source alone."""
    source = PyprojectSource(shared="", project='v = "3.12"  # Why.\n')

    with pytest.raises(DeltaError, match="edits a comment"):
        source.fold("v = '3.12'\n")


@pytest.mark.parametrize("head", ["a = true\nb = 1\n", "a = 1.0\nb = 1\n"])
def test_merge_replays_a_public_edit_to_a_value_of_a_new_type(head: str):
    """The source's ``a = 1`` does not already make the public ``true`` or ``1.0``."""
    source = PyprojectSource(shared="", project="a = 1\nb = 1\n")
    merged = source.merge(base="a = 1\nb = 1\n", head=head)
    assert merged.render() == head


@pytest.mark.parametrize(
    ("current", "head", "match"),
    [
        (
            "b = 4\nc = 1\n",
            "b = 3\nc = 1\n",
            (
                r"^The source changed 'b' since the public base, and the public edit "
                r"changes it too$"
            ),
        ),
        ("c = 1\n", "b = 3\nc = 1\n", r"changed 'b'"),
        ("[t]\nk = 2\n", "[t]\nk = 3\n", r"changed 't\.k'"),
        ("b = 1\nc = 1\nd = 1\n", "b = 1\nc = 1\nd = 2\n", r"changed 'd'"),
        ("b = 1\nc = 2\n", "b = 1\n", r"changed 'c'"),
    ],
)
def test_merge_reports_a_value_both_sides_changed(current: str, head: str, match: str):
    source = PyprojectSource(shared="", project=current)
    base = "[t]\nk = 1\n" if current.startswith("[t]") else "b = 1\nc = 1\n"
    with pytest.raises(DeltaConflictError, match=match):
        source.merge(base=base, head=head)


def test_merge_of_an_edit_the_source_already_made_changes_nothing():
    source = PyprojectSource(shared="", project="c = 1\n")
    assert source.merge(base="b = 1\nc = 1\n", head="c = 1\n") == source


def test_merge_reports_an_edit_that_no_longer_applies():
    """A key both sides deleted agrees in value, but the delete has nothing to take."""
    source = PyprojectSource(shared="", project="c = 1\n")
    with pytest.raises(DeltaConflictError, match="no longer applies"):
        source.merge(base="b = 1\nc = 1\n", head="c = 2\n")


def test_merge_refuses_a_comment_edit_whatever_the_drift():
    source = PyprojectSource(shared="", project="# New.\nb = 1\nc = 1\n")
    with pytest.raises(DeltaError, match="comments are maintained") as err:
        source.merge(base="b = 1\nc = 1\n", head="b = 1\n# Mine.\nc = 1\n")
    assert not isinstance(err.value, DeltaConflictError)


@pytest.mark.parametrize(
    ("base", "delta"),
    [
        ('a = "s"\n', '"+a" = ["x"]\n'),
        ('a = "s"\n', '"-a" = ["s"]\n'),
        ("[a]\nx = 1\n", '"+a" = [1]\n'),
        ("a = [1]\n", '"+a" = 2\n'),
        ("a = [1]\n", '"-a" = 1\n'),
        ("[[a]]\nn = 1\n", '"+a" = [1]\n'),
    ],
)
def test_render_rejects_a_list_operation_on_a_non_list(base: str, delta: str):
    with pytest.raises(DeltaError, match="'a'"):
        render(_doc(base), _doc(delta))


def test_render_appends_tables_to_an_array_with_their_comments():
    base = _doc('[[g]]\nname = "a"\n')
    delta = _doc('# Why b.\n[["+g"]]\n# Inner.\nname = "b"  # Trailing.\n')
    out = render(base, delta)
    assert _plain(out) == {"g": [{"name": "a"}, {"name": "b"}]}
    assert _comment_texts(out) == ["# Why b.", "# Inner.", "# Trailing."]
    assert out.index("# Why b.") < out.rindex("[[g]]")


def test_render_reads_a_comment_only_delta_as_the_comment_it_spells():
    """A hand-written delta of comments alone stays where its closing line puts it.

    ``derive`` closes a preamble with a blank line and writes a footer bare, so a
    bare run replaces the footer; a closed run, the preamble. Either way it lands
    where ``derive`` would have written it, never somewhere a human did not mean.
    """
    base = _doc("b = 2\n# end\n")
    assert render(base, _doc("# Fin.\n")) == "b = 2\n# Fin.\n"
    assert render(base, _doc("# Top.\n\n")) == "# Top.\n\nb = 2\n# end\n"


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("b = 2\n", "b   =   2\n", True),
        ('u = "x#y"\n', 'u   =   "x#y"\n', True),
        ("x = nan\n", "x = nan\n", True),
        ("x = 1.0\n", "x = 1.00\n", True),
        ("[a]\nx = 1\n[b]\ny = 1\n", "[a]\nx = 1\n\n[b]\ny = 1\n", False),
        ("[a]\nx = 1\n\n[b]\ny = 1\n", "[a]\nx = 1\n\n [b]\ny = 1\n", False),
        (
            "a = [\n    1,\n    # N.\n]\nb = 1\n",
            "a = [\n    1,\n]\n# N.\nb = 1\n",
            False,
        ),
        ("a = [\n    1,\n]  # N.\nb = 1\n", "a = [\n    1,\n]\n# N.\nb = 1\n", False),
        ("b = 2\n", "b = 3\n", False),
        ("b = 2\n", "# Why.\nb = 2\n", False),
        ("b = 2\n", "b = 2  # Why.\n", False),
        ("b = 2\n", "b = 2\n# End.\n", False),
        ("# N.\na = 1\nb = 2\nc = 1\n", "a = 1\nb = 2\n# N.\nc = 1\n", False),
        ("a = 1\nb = 2\n", "b = 2\na = 1\n", False),
        ("a = [\n  1,\n  # N.\n  2,\n]\n", "a = [\n  # N.\n  1,\n  2,\n]\n", False),
        ("[t]\na = 1\n\n[u]\nb = 1\n", "[u]\nb = 1\n\n[t]\na = 1\n", False),
        ("[t]  # N.\na = 1\n", "[t]\n# N.\na = 1\n", False),
        ("a = [1, 2]\n", "a = [\n    1,\n    2,\n]\n", True),
        # ``1``, ``1.0`` and ``true`` are three values, and NaN is not a string.
        ("x = 1\n", "x = 1.0\n", False),
        ("x = 1\n", "x = true\n", False),
        ("x = nan\n", 'x = "nan"\n', False),
    ],
)
def test_same_render_ignores_spelling_but_not_comments(
    left: str,
    right: str,
    same: bool,
):
    assert same_render(left, right) is same


def test_same_render_reports_malformed_toml_as_a_delta_error():
    with pytest.raises(DeltaError, match="Cannot parse"):
        same_render("a = [\n", "a = 1\n")


_BASE = """\
[project]

# copybarista:internal:start
name = "root"
# copybarista:internal:end

[groups]
lint = ["ruff"]
private = ["torch"]  # copybarista:internal

[tool.x]
paths = ["src/stubs"]
# name = "@@PKG@@"  # copybarista:external
"""

_PROJECT = """\
[project]
name = "pkg"
version = "0"  # copybarista:internal
# dynamic = ["version"]  # copybarista:external
dependencies = [
    # Why y.
    "y>=1",
]

[groups]
test = ["pytest"]

# copybarista:internal:start
[tool.uv]
package = false
# copybarista:internal:end

# copybarista:external:start
# [tool.x]
# # Why z.
# z = 1
# copybarista:external:end
"""


def _files(tmp_path: Path, *, project: str = _PROJECT) -> FileSelection:
    """Write both files under ``tmp_path``; return the selection naming them."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pyproject.toml").write_text(_BASE)
    (tmp_path / "pkg/pyproject.toml").write_text(project)
    return FileSelection(
        include=("**",),
        exclude=(),
        pyproject="pkg/pyproject.toml",
        pyproject_base="pyproject.toml",
        pyproject_replace=(("src/stubs", "typings"), ("@@PKG@@", "pkg")),
    )


def test_source_merges_the_project_file_over_the_base(tmp_path: Path):
    source = PyprojectSource.load(_files(tmp_path), source_ref=tmp_path)
    assert _plain(source.render()) == {
        "project": {"name": "pkg", "dynamic": ["version"], "dependencies": ["y>=1"]},
        "groups": {"lint": ["ruff"], "test": ["pytest"]},
        "tool": {"x": {"paths": ["typings"], "name": "pkg", "z": 1}},
    }
    assert "    # Why y.\n" in source.render()
    assert "# Why z.\nz = 1\n" in source.render()
    assert "copybarista" not in source.render()


@pytest.mark.parametrize(
    "project",
    [
        "# copybarista:internal:start\na = 1\n",
        "# copybarista:external:start\n# a = 1\n",
        "a = [\n",
        "# a = [  # copybarista:external\n",
    ],
)
def test_source_names_the_file_it_cannot_read(tmp_path: Path, project: str):
    files = _files(tmp_path, project=project)
    with pytest.raises(DeltaError, match=r"^Cannot parse pkg/pyproject\.toml"):
        PyprojectSource.load(files, source_ref=tmp_path)


def test_source_names_a_base_it_cannot_read(tmp_path: Path):
    files = _files(tmp_path)
    (tmp_path / "pyproject.toml").write_text("a = [\n")
    with pytest.raises(DeltaError, match=r"^Cannot parse pyproject\.toml: "):
        PyprojectSource.load(files, source_ref=tmp_path)


def test_source_reports_a_non_utf8_file(tmp_path: Path):
    files = _files(tmp_path)
    (tmp_path / "pyproject.toml").write_bytes(b'a = "\xff"\n')
    with pytest.raises(DeltaError, match=r"pyproject\.toml"):
        PyprojectSource.load(files, source_ref=tmp_path)


def test_source_reports_a_replacement_that_breaks_toml(tmp_path: Path):
    files = replace(_files(tmp_path), pyproject_replace=(("ruff", '"'),))
    with pytest.raises(DeltaError, match="after its replacements"):
        PyprojectSource.load(files, source_ref=tmp_path)


@pytest.mark.parametrize("marker", ["internal", "external"])
def test_a_source_built_with_an_unclosed_block_says_where(marker: str):
    source = PyprojectSource(shared="", project=f"# copybarista:{marker}:start\n")
    error = (
        r"^Cannot parse the project file: "
        r"Transformation 'the project file' did not find end marker"
    )
    with pytest.raises(DeltaError, match=error):
        source.render()
    with pytest.raises(DeltaError, match=error):
        source.fold("")


@pytest.mark.parametrize("line", ["a = 1  ", "a = 1  # X"])
def test_render_keeps_all_of_the_last_line(line: str):
    source = PyprojectSource(shared=f"{line}\n\n", project="")
    assert source.render() == f"{line}\n"


def test_render_ends_in_one_newline():
    assert PyprojectSource(shared='a = "é"\n\n\n', project="").render() == 'a = "é"\n'


def test_rendered_pyproject_and_inputs_follow_the_config(tmp_path: Path):
    files = _files(tmp_path)
    head = (
        '[workflow]\nname = "d"\nmode = "squash"\nsource_root = "pkg"\n'
        '\n[files]\ninclude = ["**"]\n'
    )
    config = tmp_path / "copy.barista.toml"
    config.write_text(head)
    assert rendered_pyproject(config, source_ref=tmp_path) == ""
    assert pyproject_inputs(config) == ()
    config.write_text(
        f'{head}\n[files.pyproject]\nproject = "pkg/pyproject.toml"\n'
        'base = "pyproject.toml"\n\n[files.pyproject.replace]\n'
        '"src/stubs" = "typings"\n"@@PKG@@" = "pkg"\n',
    )
    assert load_config(config).files == files
    source = PyprojectSource.load(files, source_ref=tmp_path)
    assert rendered_pyproject(config, source_ref=tmp_path) == source.render()
    assert pyproject_inputs(config) == ("pkg/pyproject.toml", "pyproject.toml")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('"y>=1"', '"y>=2"'),
        ('    "y>=1",\n', '    "y>=1",\n    "z",\n'),
        ('test = ["pytest"]', 'test = ["pytest", "z"]'),
        ("[project]\n", '[project]\nreadme = "R.md"\n'),
        ("[groups]", '[project.scripts]\nrun = "pkg:main"\n\n[groups]'),
        ("z = 1\n", "z = 1\n\n[tool.new]\nk = 1\n"),
    ],
)
def test_fold_writes_a_public_edit_into_the_project_file(
    tmp_path: Path,
    before: str,
    after: str,
):
    source = PyprojectSource.load(_files(tmp_path), source_ref=tmp_path)
    public = source.render().replace(before, after, 1)
    assert public != source.render()

    folded = source.fold(public)

    assert folded.render() == public
    assert folded.shared == source.shared
    # The lines only one side sees stay as they were.
    for block in ("internal:start", "external:start"):
        i = _PROJECT.index(f"# copybarista:{block}")
        assert _PROJECT[i : _PROJECT.index(":end", i)] in folded.project
    assert 'version = "0"  # copybarista:internal\n' in folded.project


@pytest.mark.parametrize(
    ("before", "after", "path"),
    [
        # The base's key, a new key in the base's table, and an external one.
        ('lint = ["ruff"]', 'lint = ["ruff", "typos"]', "groups.lint"),
        ('name = "pkg"\nz', 'name = "pkg"\nnew = 2\nz', "tool.x.new"),
        ("z = 1", "z = 2", "tool.x.z"),
        ('lint = ["ruff"]\n', "", "groups.lint"),
        ("z = 1\n", "z = 1\n\n[tool.x.sub]\nk = 1\n", "tool.x.sub.k"),
        ("z = 1\n", "z = 1\n\n[[tool.x.sub]]\nk = 1\n", "tool.x.sub"),
    ],
)
def test_fold_refuses_an_edit_the_project_file_does_not_hold(
    tmp_path: Path,
    before: str,
    after: str,
    path: str,
):
    source = PyprojectSource.load(_files(tmp_path), source_ref=tmp_path)
    public = source.render()
    # ``[tool.x]`` states ``name`` last, whichever comment the merge puts between.
    public = public.replace("# Why z.\n", "")
    source = PyprojectSource(
        shared=source.shared,
        project=source.project.replace("# # Why z.\n", ""),
    )
    assert source.render() == public
    assert before in public
    with pytest.raises(
        DeltaError,
        match=(
            rf"^The public pyproject\.toml edits '{re.escape(path)}', which the "
            r"package's own pyproject\.toml does not hold; it is maintained in the "
            r"source repository, so propose that change there$"
        ),
    ):
        source.fold(public.replace(before, after, 1))


def test_fold_refuses_a_shared_edit_after_an_array_the_project_file_may_add(
    tmp_path: Path,
):
    source = PyprojectSource.load(_files(tmp_path), source_ref=tmp_path)
    public = source.render().replace(
        "[groups]\n",
        '[[project.people]]\nname = "p"\n\n[groups]\n',
    )
    assert source.fold(public).render() == public
    with pytest.raises(DeltaError, match=r"edits 'groups\.lint', which"):
        source.fold(public.replace('["ruff"]', '["ruff", "typos"]'))


def _doc(text: str) -> str:
    return textwrap.dedent(text)


def _plain(text: str) -> dict[str, object]:
    return from_plain(tomllib.loads(text), dict[str, object])


def _comment_texts(text: str) -> list[str]:
    """Return each comment in ``text`` from its ``#``, in order."""
    return [
        line[line.index("#") :].strip() for line in text.splitlines() if "#" in line
    ]


if __name__ == "__main__":
    from copybarista.lib.testing.runner import test_main

    test_main(__file__)
