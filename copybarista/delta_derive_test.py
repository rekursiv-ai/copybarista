from __future__ import annotations

import pytest

from copybarista.delta_derive import derive_values
from copybarista.delta_render import render


@pytest.mark.parametrize(
    ("base", "target"),
    [
        # A key or table whose own name reads as an operation.
        ("[t]\na = 1\n", '[t]\na = 1\n"-x" = 2\n"!y" = [1]\n'),
        ('[t]\n"-x" = 2\nb = 1\n', '[t]\n"-x" = 3\nb = 1\n'),
        ('[t]\n"-x" = 2\nb = 1\n', '[t]\nn = 0\n"-x" = 2\nb = 1\n'),
        ("[t]\na = 1\n", '[t]\na = 1\n\n["+u"]\nb = 1\n'),
        ("[t]\na = 1\n", '[t]\na = 1\n\n[["!i"]]\nb = 1\n'),
        # Keys that move, arrays of tables that change or go.
        ("a = 1\nb = 2\n", "b = 2\na = 1\n"),
        ("[[i]]\nn = 1\n\n[[i]]\nn = 2\n", "[[i]]\nn = 1\n\n[[i]]\nn = 3\n"),
        ("[t]\na = 1\n\n[[t.i]]\nn = 1\n", "[t]\na = 1\n"),
        # A table emptied of its keys but not its subtables keeps its comments.
        (
            "# About t.\n[t]  # Why.\nx = 1\n\n[t.u]\nb = 1\n",
            "# About t.\n[t]  # Why.\n\n[t.u]\nb = 1\n",
        ),
        ("a = [1, 2]\n", "a = [2, 1]\n"),
        ("a = [1, 1]\n", "a = [1]\n"),
        # A list whose layout changes with its entries is stated whole.
        ("a = [1, 2]\n", "a = [\n    1,\n    3,\n]\n"),
    ],
)
def test_derived_values_render_the_target(base: str, target: str):
    assert render(base, derive_values(base, target)) == target


@pytest.mark.parametrize(
    ("base", "target"),
    [
        ("# A.\na = 1\n", "# B.\na = 1\n"),
        ("a = 1  # A.\n", "a = 1\n"),
        ('w = [\n    # A.\n    "x",\n]\n', 'w = [\n    "x",\n]\n'),
        # A table the base already holds empty keeps its comments to the base.
        ("# About t.\n[t]  # Why.\n\n[t.u]\nb = 1\n", "[t]\n\n[t.u]\nb = 1\n"),
    ],
)
def test_derive_values_of_a_comment_edit_is_empty(base: str, target: str):
    assert derive_values(base, target) == ""


def test_derive_values_keeps_table_comments_when_its_last_key_is_deleted() -> None:
    base = "a = 1\n\n# About t.\n[t]  # Why.\n# About x.\nx = 2\n"
    target = "a = 1\n\n[t]\n"
    expected = "a = 1\n\n# About t.\n[t]  # Why.\n"

    assert render(base, derive_values(base, target)) == expected


@pytest.mark.parametrize(
    ("base", "target"),
    [
        ('a = "x"  # Why.\nb = 1\n', "a = 'x'  # Why.\nb = 1\n"),
        ("a = 1  # A.\nb = 2  # B.\n", "b = 2  # B.\na = 1  # A.\n"),
        (
            "[t]\n# Why a.\na = 1\n# Why b.\nb = 2\nc = 3\n",
            "[t]\n# Why b.\nb = 2\n# Why a.\na = 1\nc = 3\n",
        ),
        # Beside them, a new key or table renders as ``derive`` writes one.
        ("a = 1  # A.\n", "a = 1  # A.\nb = 2\n"),
        ("a = 1  # A.\n", "a = 1  # A.\n\n[t]\nk = 1\n"),
    ],
    ids=[
        "requoted",
        "moved",
        "moved under its comment lines",
        "a key added",
        "a table added",
    ],
)
def test_derive_values_writes_a_value_it_respells_or_moves_with_its_comments(
    base: str,
    target: str,
):
    """Only a value left as it stood is no edit; one written keeps its comments."""
    assert render(base, derive_values(base, target)) == target


@pytest.mark.parametrize(
    ("base", "target"),
    [
        ("a = 1  # Why.\nb = 1\n", "a = true  # Why.\nb = 1\n"),
        ("a = 1  # Why.\nb = 1\n", "a = 1.0  # Why.\nb = 1\n"),
        ("w = [\n    # A.\n    1,\n]\n", "w = [\n    # A.\n    true,\n]\n"),
    ],
)
def test_derive_values_keeps_the_comments_beside_a_value_of_a_new_type(
    base: str,
    target: str,
):
    """``1`` to ``true`` or ``1.0`` is a value edit, though Python's ``==`` disagrees."""
    assert render(base, derive_values(base, target)) == target


@pytest.mark.parametrize(
    ("base", "target", "rendered"),
    [
        pytest.param(
            "w = [\n    # A.\n    1,\n    # B.\n    2,\n]\n",
            "w = [1]\n",
            "w = [\n    # A.\n    1,\n]\n",
            id="removed",
        ),
        pytest.param(
            "w = [\n    # A.\n    1,\n]\n",
            "w = [1, 2]\n",
            "w = [\n    # A.\n    1,\n    2,\n]\n",
            id="appended",
        ),
    ],
)
def test_derive_values_keeps_each_kept_entry_s_comments_as_a_list_changes_length(
    base: str,
    target: str,
    rendered: str,
):
    """A removed entry takes the comments only it used; a kept one keeps its own."""
    assert render(base, derive_values(base, target)) == rendered


@pytest.mark.parametrize(
    ("base", "target", "rendered"),
    [
        pytest.param(
            "a = 1\nb = 1\n",
            "a = 2\nb = 1\n",
            "a = 2\nb = 1\n",
            id="no-remark",
        ),
        # A remark beside a multi-line value has no one line to sit on in a new one.
        pytest.param(
            'a = """x\ny"""  # Why.\n',
            'a = "z"\n',
            'a = "z"\n',
            id="multi-line",
        ),
        pytest.param(
            'a = "z"  # Why.\n',
            'a = """x\ny"""\n',
            'a = """x\ny"""\n',
            id="becomes-multi-line",
        ),
        # A one-line list keeps its remark through a by-entry edit.
        pytest.param(
            "w = [1, 2]  # Why.\n",
            "w = [1, 3]\n",
            "w = [1, 3]  # Why.\n",
            id="one-line-list",
        ),
        # Repeated or reordered entries cannot say whose comments are whose.
        pytest.param(
            'w = [\n    # A.\n    "x",\n    "x",\n]\n',
            'w = ["x"]\n',
            'w = ["x"]\n',
            id="repeated",
        ),
        pytest.param(
            'w = [\n    # A.\n    "x",\n    "y",\n]\n',
            'w = ["y", "z", "x"]\n',
            'w = ["y", "z", "x"]\n',
            id="reordered",
        ),
    ],
)
def test_derive_values_drops_comments_it_cannot_place(
    base: str,
    target: str,
    rendered: str,
):
    assert render(base, derive_values(base, target)) == rendered


if __name__ == "__main__":
    from copybarista.lib.testing.runner import test_main

    test_main(__file__)
