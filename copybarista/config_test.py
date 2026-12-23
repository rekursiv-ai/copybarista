"""Tests for Copybarista TOML configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING

import re
import tomllib

import pytest

from copybarista.config import (
    DEFAULT_PYTHON_EXCLUDES,
    FileMove,
    Transform,
    load_config,
    parse_config,
    reverse_file_moves,
    reverse_move_transforms,
    workflow_to_toml,
)
from copybarista.errors import ConfigError


if TYPE_CHECKING:
    from pathlib import Path


def test_loads_sample_style_config(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [destination.folder]
        path = "/tmp/copybarista-demo"

        [files]
        include = ["**"]
        exclude = ["build/**", "**/__pycache__/**"]

        [[transform]]
        type = "replace"
        path = "demo_test.py"
        before = "from internal.demo import"
        after = "from demo import"

        [[transform]]
        type = "strip_block"
        path = "README.md"
        start = "<!-- copybarista:strip:start -->"
        end = "<!-- copybarista:strip:end -->"
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.name == "demo"
    assert config.mode == "squash"
    assert config.source_root == "project"
    assert config.files.include == ("**",)
    assert config.files.exclude == ("build/**", "**/__pycache__/**")
    assert config.files.moves == ()
    assert [transform.type for transform in config.transforms] == [
        "replace",
        "strip_block",
    ]


def test_loads_moves_config(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[files.moves]]
        path = ""
        destination = "pkg"

        [[files.moves]]
        path = "pkg/README.md"
        destination = "README.md"

        [[files.moves]]
        path = "pkg/.github"
        destination = ".github"
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert [(move.path, move.destination) for move in config.files.moves] == [
        ("", "pkg"),
        ("pkg/README.md", "README.md"),
        ("pkg/.github", ".github"),
    ]
    # Writer round-trip: the ordered moves survive re-serialization verbatim.
    serialized = workflow_to_toml(config)
    assert "[[files.moves]]" in serialized
    assert 'destination = "pkg"' in serialized
    assert 'path = "pkg/README.md"' in serialized
    reparsed = parse_config(tomllib.loads(serialized))
    assert reparsed.files.moves == config.files.moves


def test_relocated_entries_round_trip_in_order(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        source_root = "internal/pkg"

        [[files.relocated]]
        public = "typings/torch"
        source = "internal/pkg/.export/typings/torch"

        [[files.relocated]]
        public = "typings"
        source = "shared/stubs"
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert [(r.public, r.source) for r in config.files.relocated] == [
        ("typings/torch", "internal/pkg/.export/typings/torch"),
        ("typings", "shared/stubs"),
    ]
    reparsed = parse_config(tomllib.loads(workflow_to_toml(config)))
    assert reparsed.files.relocated == config.files.relocated


def test_rejects_move_with_empty_destination_and_nonempty_path():
    """A non-whole-tree move with empty destination flattens irreversibly.

    Forward placement strips the ``path`` prefix, but the import reverse cannot
    re-prefix an ambiguous root path, so such a move is not invertible. The
    parser must reject it, matching the ``move`` transform's non-empty
    destination requirement.
    """
    raw = tomllib.loads(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[files.moves]]
        path = "sub"
        destination = ""
        """,
    )
    with pytest.raises(ConfigError, match="destination"):
        parse_config(raw)


def test_rejects_move_with_empty_path_and_empty_destination():
    """A move that neither prefixes nor relocates is a no-op config error."""
    raw = tomllib.loads(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[files.moves]]
        path = ""
        destination = ""
        """,
    )
    with pytest.raises(ConfigError, match="destination"):
        parse_config(raw)


def test_rejects_identity_move():
    """A move whose ``path`` equals its ``destination`` relocates nothing.

    Forward placement is a no-op, but the reverse reports ``moved=True`` for it,
    which can mis-route root-file ownership on import. Reject it at parse.
    """
    raw = tomllib.loads(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[files.moves]]
        path = "docs"
        destination = "docs"
        """,
    )
    with pytest.raises(ConfigError, match="relocate"):
        parse_config(raw)


def test_rejects_non_injective_move_sequence():
    """Two moves mapping distinct subtrees to one destination are not invertible.

    Disjoint-filename subtrees merge without an export-time collision, so the
    guard never fires, and the import reverse first-match-wins mis-routes. The
    move sequence must be injective (no two entries share a destination) so
    ``reverse_file_moves`` is an exact inverse.
    """
    raw = tomllib.loads(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[files.moves]]
        path = ""
        destination = "pub"

        [[files.moves]]
        path = "pub/a"
        destination = "z"

        [[files.moves]]
        path = "pub/b"
        destination = "z"
        """,
    )
    with pytest.raises(ConfigError, match="destination"):
        parse_config(raw)


def test_rejects_replace_after_interpolating_group_absent_from_before():
    """`compile_replace` cross-checks run at parse, not deferred to export.

    A replace whose ``after`` interpolates a group its ``before`` never captures
    hard-fails at export; surfacing it at load makes ``validate`` honest.
    """
    raw = tomllib.loads(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "**/*.py"
        before = "loop.${s}"
        after = "pkg.${t}"
        regex_groups = { s = "[a-z]+", t = "[a-z]+" }
        """,
    )
    with pytest.raises(ConfigError, match="before"):
        parse_config(raw)


def test_loads_file_copy_config(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[files.copy]]
        source = "shared/json.py"
        destination = "demo/lib/json.py"
        include = ["*.py"]
        exclude = ["*_test.py"]
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert len(config.files.copy) == 1
    assert config.files.copy[0].source == "shared/json.py"
    assert config.files.copy[0].destination == "demo/lib/json.py"
    assert config.files.copy[0].include == ("*.py",)
    assert config.files.copy[0].exclude == ("*_test.py",)
    serialized = workflow_to_toml(config)
    assert "[[files.copy]]" in serialized
    assert 'source = "shared/json.py"' in serialized
    assert 'include = ["*.py"]' in serialized
    assert 'exclude = ["*_test.py"]' in serialized


def test_loads_file_write_config(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[files.write]]
        path = "demo/lib/web/__init__.py"
        content = "\\\"\\\"\\\"Web helpers.\\\"\\\"\\\"\\n"
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert len(config.files.write) == 1
    assert config.files.write[0].path == "demo/lib/web/__init__.py"
    assert config.files.write[0].content == '"""Web helpers."""\n'
    serialized = workflow_to_toml(config)
    assert "[[files.write]]" in serialized
    assert 'path = "demo/lib/web/__init__.py"' in serialized
    assert 'content = "\\"\\"\\"Web helpers.\\"\\"\\"\\n"' in serialized


def test_loads_pyproject_config(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [files.pyproject]
        project = "./project//pyproject.toml"
        base = "pyproject.toml"

        [files.pyproject.replace]
        "@@PKG@@" = "demo"
        "src/stubs" = "typings"
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.files.pyproject == "project/pyproject.toml"
    assert config.files.pyproject_base == "pyproject.toml"
    assert config.files.pyproject_replace == (
        ("@@PKG@@", "demo"),
        ("src/stubs", "typings"),
    )
    config_path.write_text(workflow_to_toml(config), encoding="utf-8")
    assert load_config(config_path).files == config.files


def test_rejects_an_unknown_pyproject_key(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files.pyproject]
        path = "x"
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=r"files\.pyproject"):
        load_config(config_path)


@pytest.mark.parametrize(
    ("table", "missing"),
    [
        ("", "project"),
        ('project = "p.toml"\n', "base"),
        ('base = "b.toml"\n', "project"),
    ],
)
def test_rejects_a_pyproject_table_missing_a_file(
    tmp_path: Path,
    table: str,
    missing: str,
):
    """An empty table would silently ship no ``pyproject.toml``."""
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        f'[workflow]\nsource_root = "project"\n\n[files.pyproject]\n{table}',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=f"needs a non-empty {missing}"):
        load_config(config_path)


def test_default_python_excludes_off_by_default(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [destination.folder]
        path = "/tmp/copybarista-demo"

        [files]
        include = ["**"]
        exclude = ["build/**"]

        [[files.copy]]
        source = "shared/pkg"
        destination = "demo/pkg"
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    # The default set is opt-in: absent the flag, nothing is prepended.
    assert config.files.use_default_python_excludes is False
    assert config.files.effective_exclude() == ("build/**",)
    assert config.files.copy[0].use_default_python_excludes is False
    assert config.files.copy[0].effective_exclude() == ()


def test_default_python_excludes_cover_build_artifacts():
    # Build outputs and coverage artifacts are Python-generated and belong in the
    # single default set, not duplicated in a second sync-only list.
    for pattern in ("build/**", "dist/**", "htmlcov/**", ".coverage"):
        assert pattern in DEFAULT_PYTHON_EXCLUDES


def test_use_default_python_excludes_opt_in(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [destination.folder]
        path = "/tmp/copybarista-demo"

        [files]
        include = ["**"]
        exclude = ["build/**"]
        use_default_python_excludes = true

        [[files.copy]]
        source = "shared/pkg"
        destination = "demo/pkg"
        use_default_python_excludes = true
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.files.use_default_python_excludes is True
    # Opting in prepends the defaults while preserving the declared exclude.
    effective = config.files.effective_exclude()
    assert ".venv/**" in effective
    assert "**/.venv/**" in effective
    assert "**/__pycache__/**" in effective
    assert "build/**" in effective
    # The raw config field stays exactly what the TOML declared.
    assert config.files.exclude == ("build/**",)
    assert config.files.copy[0].use_default_python_excludes is True
    assert ".venv/**" in config.files.copy[0].effective_exclude()
    # Round-trip preserves the opt-in on both the selection and the copy.
    serialized = workflow_to_toml(config)
    assert serialized.count("use_default_python_excludes = true") == 2


def test_loads_leak_check_policy(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [leak_check]

        [[leak_check.forbidden_path]]
        id = "private-paths"
        paths = ["private/**", "copy.barista.toml"]
        message = "source-only path"

        [[leak_check.forbidden_text]]
        id = "loop-imports"
        pattern = "\\\\binternal_pkg\\\\."
        paths = ["**/*.py"]
        exclude = ["tests/**"]
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.leak_check.forbidden_path[0].id == "private-paths"
    assert config.leak_check.forbidden_path[0].paths == (
        "private/**",
        "copy.barista.toml",
    )
    assert config.leak_check.forbidden_text[0].pattern == r"\binternal_pkg\."
    assert config.leak_check.forbidden_text[0].exclude == ("tests/**",)
    serialized = workflow_to_toml(config)
    assert "[[leak_check.forbidden_path]]" in serialized
    assert "[[leak_check.forbidden_text]]" in serialized


def test_rejects_invalid_leak_check_regex(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[leak_check.forbidden_text]]
        pattern = "["
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="forbidden_text regex"):
        load_config(config_path)


def test_rejects_file_copy_escape(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[files.copy]]
        source = "../shared/json.py"
        destination = "demo/lib/json.py"
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=r"files\.copy\.source"):
        load_config(config_path)


def test_rejects_file_write_escape(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[files.write]]
        path = "../demo/__init__.py"
        content = ""
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=r"files\.write\.path"):
        load_config(config_path)


@pytest.mark.parametrize("formatter", ["ruff_format", "biome_format"])
def test_loads_format_transforms(tmp_path: Path, formatter: str):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[transform]]
        type = "FORMATTER"
        path = "."
        """.replace("FORMATTER", formatter),
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.transforms[0].type == formatter
    assert config.transforms[0].path == "."


def test_rejects_missing_workflow(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [files]
        include = ["**"]
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="workflow"):
        load_config(config_path)


def test_rejects_unknown_top_level_key(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [authoring]
        mapping = "legacy-style-but-unsupported"
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="authoring"):
        load_config(config_path)


def test_rejects_unknown_workflow_key(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"
        last_rev_state = "unsupported"

        [files]
        include = ["**"]
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="last_rev_state"):
        load_config(config_path)


def test_workflow_defaults_globstar_to_one_or_more(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.globstar == "one_or_more"


def test_workflow_can_opt_into_zero_or_more_globstar(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"
        globstar = "zero_or_more"

        [files]
        include = ["**"]
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.globstar == "zero_or_more"


def test_rejects_unknown_globstar_value(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"
        globstar = "infinite"

        [files]
        include = ["**"]
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="globstar"):
        load_config(config_path)


def test_rejects_unsupported_mode(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "iterative"
        source_root = "project"

        [files]
        include = ["**"]
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="mode"):
        load_config(config_path)


def test_rejects_unsupported_replace_options(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "demo.py"
        before = "old"
        after = "new"
        first_only = true
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="first_only"):
        load_config(config_path)


def test_rejects_unknown_git_key(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [destination.git]
        url = "file:///tmp/demo.git"
        fetch = "unsupported"
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="fetch"):
        load_config(config_path)


def test_accepts_java_style_file_glob_syntax(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["src/{main,test}.py"]
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.files.include == ("src/{main,test}.py",)


def test_rejects_transform_path_traversal(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "../outside.py"
        before = "old"
        after = "new"
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="path"):
        load_config(config_path)


def test_rejects_empty_replace_before(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "demo.py"
        before = ""
        after = "new"
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="non-empty"):
        load_config(config_path)


def test_parses_explicit_replace_reversal(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[transform]]
        type = "replace"
        path = "pkg/*.py"
        before = "internal"
        after = "public"
        reverse_before = "public import"
        reverse_after = "internal import"
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.transforms[0].reverse_before == "public import"
    assert config.transforms[0].reverse_after == "internal import"


def _regex_groups_config(body: str) -> str:
    """Wrap a single replace transform body in a minimal workflow config."""
    return (
        '[workflow]\nname = "demo"\nmode = "squash"\nsource_root = "project"\n\n'
        '[files]\ninclude = ["**"]\n\n'
        '[[transform]]\ntype = "replace"\npath = "pkg/*.py"\n' + body
    )


def test_parses_and_round_trips_regex_groups(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        _regex_groups_config(
            'before = "internal.pkg.${s}"\n'
            'after = "pkg.${s}"\n'
            'regex_groups = { s = "[A-Za-z_]" }\n'
            "required = false\n",
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.transforms[0].regex_groups == (("s", "[A-Za-z_]"),)
    # Serialization preserves the binding so config round-trips.
    assert 'regex_groups = { s = "[A-Za-z_]" }' in workflow_to_toml(config)


def test_parses_and_round_trips_module_replace(tmp_path: Path):
    """``module = true`` lowers to the template pair the export machinery runs."""
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        _regex_groups_config(
            'before = "internal.lib.userdirs"\n'
            'after = "pkg.lib.userdirs"\n'
            "module = true\n"
            "required = false\n",
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)
    (transform,) = config.transforms

    assert transform.module is True
    assert transform.before == "internal.lib.userdirs"
    assert transform.after == "pkg.lib.userdirs"
    assert "module = true" in workflow_to_toml(config)
    assert "regex_groups" not in workflow_to_toml(config)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            'before = "internal"\nafter = "pkg"\nmodule = true\n',
            id="neither-dotted",
        ),
        pytest.param(
            'before = "internal.lib.userdirs"\nafter = "pkg.lib.${s}"\n'
            'regex_groups = { s = "[a-z]" }\nmodule = true\n',
            id="with-regex-groups",
        ),
        pytest.param(
            'before = "internal.lib.userdirs"\nafter = "pkg.lib.userdirs"\n'
            'reverse_before = "x"\nreverse_after = "y"\nmodule = true\n',
            id="with-explicit-reversal",
        ),
    ],
)
def test_rejects_malformed_module_replace(tmp_path: Path, body: str):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(_regex_groups_config(body), encoding="utf-8")

    with pytest.raises(ConfigError, match="module"):
        load_config(config_path)


def test_rejects_reversible_regex_groups_whose_reverse_cannot_compile(tmp_path: Path):
    """A reversible replace must compile in the direction import replays it.

    Import swaps ``before``/``after`` (``import_request._ReverseMatcher``), and
    ``compile_replace`` rejects an ``after`` interpolating groups absent from
    ``before``. An empty ``after`` therefore cannot reverse -- but only the
    forward direction was compiled at parse, so such a config validated clean
    and raised a raw ``ConfigError`` mid-import, escaping the importer's error
    contract.
    """
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        _regex_groups_config(
            'before = "start${block}end"\n'
            'after = ""\n'
            'regex_groups = { block = "[a-z]*" }\n',
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="not reversible"):
        load_config(config_path)


def test_accepts_forward_only_regex_groups_replace(tmp_path: Path):
    """``reversible = false`` opts a one-way replace out of the reverse check."""
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        _regex_groups_config(
            'before = "start${block}end"\n'
            'after = ""\n'
            'regex_groups = { block = "[a-z]*" }\n'
            "reversible = false\n",
        ),
        encoding="utf-8",
    )

    assert load_config(config_path).transforms[0].reversible is False


def test_rejects_invalid_regex_groups_pattern(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        _regex_groups_config(
            'before = "internal.pkg.${s}"\n'
            'after = "pkg.${s}"\n'
            'regex_groups = { s = "[unterminated" }\n',
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="not valid regex"):
        load_config(config_path)


def test_rejects_non_string_regex_groups_pattern(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        _regex_groups_config(
            'before = "internal.pkg.${s}"\nafter = "pkg.${s}"\nregex_groups = { s = 7 }\n',
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="must be a string"):
        load_config(config_path)


def test_rejects_regex_groups_with_explicit_reversal(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        _regex_groups_config(
            'before = "internal.pkg.${s}"\n'
            'after = "pkg.${s}"\n'
            'regex_groups = { s = "[A-Za-z_]" }\n'
            'reverse_before = "pkg"\n'
            'reverse_after = "internal.pkg"\n',
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="mutually exclusive"):
        load_config(config_path)


def test_rejects_unknown_transform_type(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[transform]]
        type = "regex_groups"
        path = "demo.py"
        before = "old"
        after = "new"
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="transform"):
        load_config(config_path)


def test_rejects_empty_strip_block_markers(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[transform]]
        type = "strip_block"
        path = "README.md"
        start = ""
        end = "<!-- copybarista:strip:end -->"
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="non-empty"):
        load_config(config_path)


def test_parses_move_transform(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[transform]]
        type = "move"
        path = "old/readme.md"
        destination = "new/readme.md"
        """,
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.transforms[0].type == "move"
    assert config.transforms[0].path == "old/readme.md"
    assert config.transforms[0].destination == "new/readme.md"


def test_rejects_move_glob_path(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[transform]]
        type = "move"
        path = "*.md"
        destination = "docs/readme.md"
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="exact file"):
        load_config(config_path)


def test_rejects_move_empty_destination(tmp_path: Path):
    config_path = tmp_path / "copy.barista.toml"
    config_path.write_text(
        """
        [workflow]
        name = "demo"
        mode = "squash"
        source_root = "project"

        [files]
        include = ["**"]

        [[transform]]
        type = "move"
        path = "old/readme.md"
        destination = ""
        """,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="non-empty"):
        load_config(config_path)


def test_workflow_to_toml_round_trips_every_optional_field():
    config = parse_config(
        tomllib.loads(
            '[workflow]\nname = "demo"\nmode = "squash"\n'
            'source_root = "project"\nglobstar = "zero_or_more"\n\n'
            "[destination.git]\n"
            'url = "https://example.com/demo.git"\n'
            'branch = "main"\n'
            'committer_name = "Copybarista"\n'
            'committer_email = "copybarista@example.com"\n\n'
            '[files]\ninclude = ["**"]\n\n'
            "[[leak_check.forbidden_text]]\n"
            'id = "monorepo"\n'
            'pattern = "internal[.]"\n'
            'paths = ["**/*.py"]\n'
            'exclude = ["docs/**"]\n'
            'message = "Rewrite internal imports."\n\n'
            "[[transform]]\n"
            'type = "replace"\n'
            'path = "**/*.py"\n'
            'id = "imports"\n'
            "required = false\n"
            'before = "internal.pkg"\n'
            'after = "pkg"\n'
            'reverse_before = "pkg"\n'
            'reverse_after = "internal.pkg"\n'
            "reversible = false\n\n"
            '[[transform]]\ntype = "move"\npath = "docs"\ndestination = "site"\n\n'
            "[[transform]]\n"
            'type = "strip_block"\n'
            'path = "**/*.py"\n'
            'start = "# internal:start"\n'
            'end = "# internal:end"\n'
            'else = "# internal:else"\n'
            "inclusive = false\n\n"
            "[[transform]]\n"
            'type = "internal_lines"\npath = "**/*.py"\nstart = "# internal"\n\n'
            "[[transform]]\n"
            'type = "uncomment"\n'
            'path = "**/*.py"\n'
            'start = "# public:start"\n'
            'end = "# public:end"\n',
        ),
    )

    assert parse_config(tomllib.loads(workflow_to_toml(config))) == config
    # Each field is set away from its default, so equality needs the writer.
    assert (config.globstar, config.git.committer_name, config.git.committer_email) == (
        "zero_or_more",
        "Copybarista",
        "copybarista@example.com",
    )
    assert config.leak_check.forbidden_text[0].message == "Rewrite internal imports."
    replace, move, strip_block, internal_lines, uncomment = config.transforms
    assert (replace.required, replace.reversible, replace.reverse_before) == (
        False,
        False,
        "pkg",
    )
    assert move.destination == "site"
    assert (strip_block.else_marker, strip_block.inclusive) == (
        "# internal:else",
        False,
    )
    assert internal_lines.start == "# internal"
    assert uncomment.end == "# public:end"


@pytest.mark.parametrize(
    ("tail", "message"),
    [
        pytest.param(
            'copy = ["x"]\n',
            "Each files.copy entry must be a table",
            id="copy-not-table",
        ),
        pytest.param(
            '[[files.copy]]\nsource = ""\ndestination = "d"\n',
            "files.copy source must be non-empty",
            id="copy-empty-source",
        ),
        pytest.param(
            '[[files.copy]]\nsource = "s"\ndestination = ""\n',
            "files.copy destination must be non-empty",
            id="copy-empty-destination",
        ),
        pytest.param(
            'relocated = ["x"]\n',
            "Each files.relocated entry must be a table",
            id="relocated-not-table",
        ),
        pytest.param(
            'moves = ["x"]\n',
            "Each files.moves entry must be a table",
            id="moves-not-table",
        ),
        pytest.param(
            '[[files.relocated]]\npublic = ""\nsource = "x"\n',
            "needs a non-empty public and source",
            id="relocated-empty-public",
        ),
        pytest.param(
            'write = ["x"]\n',
            "Each files.write entry must be a table",
            id="write-not-table",
        ),
        pytest.param(
            '[[files.write]]\npath = ""\ncontent = ""\n',
            "files.write path must be non-empty",
            id="write-empty-path",
        ),
        pytest.param('copy = "x"\n', "copy must be a list", id="copy-not-list"),
        pytest.param(
            'exclude = "**"\n',
            "exclude must be a list of strings",
            id="exclude-not-list",
        ),
        pytest.param(
            "exclude = [1]\n",
            "exclude must be a list of strings",
            id="exclude-not-strings",
        ),
        pytest.param(
            'exclude = ["[ab"]\n',
            "files.exclude: Unbalanced glob syntax",
            id="exclude-bad-glob",
        ),
        pytest.param(
            '[destination]\nfolder = "x"\n',
            "destination.folder must be a table",
            id="folder-not-table",
        ),
        pytest.param(
            '[destination]\ngit = "x"\n',
            "destination.git must be a table",
            id="git-not-table",
        ),
        pytest.param(
            '[leak_check]\nforbidden_text = ["x"]\n',
            "Each leak_check.forbidden_text entry must be a table",
            id="forbidden-text-not-table",
        ),
        pytest.param(
            '[[leak_check.forbidden_text]]\npattern = ""\n',
            "leak_check.forbidden_text pattern must be non-empty",
            id="forbidden-text-empty-pattern",
        ),
        pytest.param(
            '[leak_check]\nforbidden_path = ["x"]\n',
            "Each leak_check.forbidden_path entry must be a table",
            id="forbidden-path-not-table",
        ),
        pytest.param(
            "[[leak_check.forbidden_path]]\npaths = []\n",
            "leak_check.forbidden_path paths must be non-empty",
            id="forbidden-path-empty-paths",
        ),
        pytest.param(
            '[[transform]]\ntype = "move"\npath = "[ab"\ndestination = "d"\n',
            "Unbalanced glob syntax",
            id="transform-bad-glob",
        ),
        pytest.param(
            '[[transform]]\ntype = 7\npath = "a"\n',
            "type must be a string",
            id="type-not-string",
        ),
        pytest.param(
            '[[transform]]\ntype = "move"\npath = "a"\nrequired = "yes"\n',
            "required must be a boolean",
            id="required-not-bool",
        ),
        pytest.param(
            '[[transform]]\ntype = "replace"\npath = "a"\nbefore = "x"\n'
            'after = "y"\nregex_groups = "s"\n',
            "replace regex_groups must be a table",
            id="regex-groups-not-table",
        ),
        pytest.param(
            '[[transform]]\ntype = "replace"\npath = "a"\nbefore = "x"\n'
            'after = "y"\nreverse_before = "y"\n',
            "reverse_before and reverse_after must be set together",
            id="reverse-before-alone",
        ),
        pytest.param(
            '[[transform]]\ntype = "replace"\npath = "a"\nbefore = "x"\n'
            'after = "y"\nreverse_before = ""\nreverse_after = ""\n',
            "replace reverse_before must be non-empty",
            id="reverse-before-empty",
        ),
        pytest.param(
            '[[transform]]\ntype = "ruff_format"\npath = "**/*.py"\n',
            "ruff_format path must be an exact file or directory",
            id="ruff-format-glob",
        ),
        pytest.param(
            '[[transform]]\ntype = "biome_format"\npath = "**/*.ts"\n',
            "biome_format path must be an exact file or directory",
            id="biome-format-glob",
        ),
        pytest.param(
            '[[transform]]\ntype = "internal_lines"\npath = "a"\nstart = ""\n',
            "internal_lines start marker must be non-empty",
            id="internal-lines-empty-start",
        ),
        pytest.param(
            '[[transform]]\ntype = "uncomment"\npath = "a"\nstart = ""\n',
            "uncomment start marker must be non-empty",
            id="uncomment-empty-start",
        ),
    ],
)
def test_parse_config_names_each_malformed_field(tail: str, message: str):
    with pytest.raises(ConfigError, match=re.escape(message)):
        parse_config(tomllib.loads(_workflow(tail)))


def test_parse_config_rejects_a_transform_that_is_not_a_table():
    # A top-level key must precede every table, so it leads the document.
    with pytest.raises(ConfigError, match="Each transform entry must be a table"):
        parse_config(tomllib.loads('transform = ["x"]\n' + _workflow("")))


@pytest.mark.parametrize(
    ("public", "source"),
    [
        ("pkg/__init__.py", "_stubs/pkg/__init__.py"),
        ("pkg", "_stubs/pkg"),
        ("other.py", "other.py"),
    ],
)
def test_reverse_move_transforms_undoes_each_move_transform(public: str, source: str):
    transforms = (
        Transform(id="r", type="replace", path="**", before="a", after="b"),
        Transform(id="m", type="move", path="_stubs/pkg", destination="pkg"),
    )

    assert reverse_move_transforms(public_path=public, transforms=transforms) == source


@pytest.mark.parametrize(
    ("public", "source", "moved"),
    [
        # Back-moved to the root, then under the whole-tree move: source-root relative.
        ("README.md", "README.md", True),
        ("pkg/core.py", "core.py", True),
        ("docs/a.md", "docs/a.md", True),
        ("outside.txt", "outside.txt", False),
    ],
)
def test_reverse_file_moves_undoes_the_moves_in_reverse_order(
    public: str,
    source: str,
    moved: bool,
):
    moves = (
        FileMove(path="", destination="pkg"),
        FileMove(path="pkg/README.md", destination="README.md"),
        FileMove(path="pkg/docs", destination="docs"),
    )

    assert reverse_file_moves(public, moves) == (source, moved)


def test_load_config_reads_a_copy_bara_sky_workflow(tmp_path: Path):
    sky = tmp_path / "copy.bara.sky"
    sky.write_text(
        "core.workflow(\n"
        '    name = "publish",\n'
        "    origin = folder.origin(),\n"
        "    destination = folder.destination(),\n"
        '    origin_files = glob(["**"]),\n'
        '    destination_files = glob(["**"]),\n'
        '    authoring = authoring.pass_thru("Demo <demo@copybarista.test>"),\n'
        '    mode = "SQUASH",\n'
        ")\n",
        encoding="utf-8",
    )

    assert load_config(sky, workflow_name="publish").name == "publish"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param(None, "Cannot read config", id="missing"),
        pytest.param("[workflow\n", "Invalid TOML in config", id="invalid-toml"),
    ],
)
def test_load_config_names_a_file_it_cannot_read(
    tmp_path: Path,
    text: str | None,
    message: str,
):
    config_path = tmp_path / "copy.barista.toml"
    if text is not None:
        config_path.write_text(text, encoding="utf-8")

    with pytest.raises(ConfigError, match=message):
        load_config(config_path)


def _workflow(tail: str) -> str:
    """Return minimal ``[workflow]`` and ``[files]`` tables, then ``tail``."""
    return (
        '[workflow]\nname = "demo"\nmode = "squash"\nsource_root = "project"\n'
        '[files]\ninclude = ["**"]\n' + tail
    )


if __name__ == "__main__":
    from copybarista.lib.testing.runner import test_main

    test_main(__file__)
