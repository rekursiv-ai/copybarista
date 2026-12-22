"""Tests for regex-group replacement templates."""

from __future__ import annotations

from typing import Final

import pytest

from copybarista.errors import ConfigError
from copybarista.template import (
    compile_module_replace,
    compile_replace,
    literal_segments,
    replace_template,
)


_NAMESPACE_GROUPS = (("s", "[A-Za-z_]"),)
# A neutral internal namespace collapsed to a short public package name.
_BEFORE = "acme.internal.widget.${s}"
_AFTER = "widget.${s}"


def _forward(before: str, after: str, groups: tuple[tuple[str, str], ...], text: str):
    return compile_replace(before=before, after=after, regex_groups=groups).apply(text)


def _reverse(before: str, after: str, groups: tuple[tuple[str, str], ...], text: str):
    return compile_replace(before=after, after=before, regex_groups=groups).apply(text)


def test_literal_segments_match_verbatim_and_group_reemits_capture() -> None:
    template = compile_replace(
        before="foo${x}bar",
        after="bar${x}foo",
        regex_groups=(("x", "[A-Z]+"),),
    )
    assert template.apply("fooABCbar") == "barABCfoo"


def test_count_reports_number_of_matches() -> None:
    template = compile_replace(
        before="x.${s}",
        after="y.${s}",
        regex_groups=(("s", "[a-z]"),),
    )
    assert template.count("x.a and x.b but not xz") == 2
    assert template.count("nothing here") == 0


def test_pure_interpolation_rewrites_and_counts_without_literal_text() -> None:
    template = compile_replace(
        before="${word}",
        after="<${word}>",
        regex_groups=(("word", "[a-z]+"),),
    )

    assert template.apply_counted("one 12 two") == ("<one> 12 <two>", 2)
    assert template.apply_counted("123") == ("123", 0)


def test_dotted_submodule_reverse_rewrites_only_real_module_tokens() -> None:
    # Reverse rewrites a genuine submodule reference.
    assert (
        _reverse(_BEFORE, _AFTER, _NAMESPACE_GROUPS, "widget.providers.x")
        == "acme.internal.widget.providers.x"
    )
    # Reverse leaves an identifier substring untouched.
    assert (
        _reverse(_BEFORE, _AFTER, _NAMESPACE_GROUPS, "self.widget_state")
        == "self.widget_state"
    )
    # Reverse leaves a dotfile untouched (anchored on identifier-start after dot).
    assert (
        _reverse(_BEFORE, _AFTER, _NAMESPACE_GROUPS, '".widget" / "rules"')
        == '".widget" / "rules"'
    )
    # Reverse leaves sentence-end prose untouched.
    assert (
        _reverse(_BEFORE, _AFTER, _NAMESPACE_GROUPS, "config for widget.")
        == "config for widget."
    )


def test_dotted_submodule_round_trips() -> None:
    src = "acme.internal.widget.providers.load()"
    public = _forward(_BEFORE, _AFTER, _NAMESPACE_GROUPS, src)
    assert public == "widget.providers.load()"
    assert _reverse(_BEFORE, _AFTER, _NAMESPACE_GROUPS, public) == src


def test_literal_import_boundary_leaves_dotted_import_alone() -> None:
    # A literal trailing space anchors the bare package import; a dotted import
    # keeps its dot and is left to the submodule rule. No regex group needed.
    before, after = "from acme.internal.widget ", "from widget "
    assert (
        compile_replace(before=after, after=before, regex_groups=()).apply(
            "from widget import x",
        )
        == "from acme.internal.widget import x"
    )
    assert (
        compile_replace(before=after, after=before, regex_groups=()).apply(
            "from widget.providers import y",
        )
        == "from widget.providers import y"
    )


def test_rejects_undefined_group() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^replace references undefined regex_groups: missing, other$",
    ):
        compile_replace(before="a${missing}b${other}", after="ab", regex_groups=())


def test_rejects_group_unused_by_before() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^replace regex_groups never matched by before: x, y$",
    ):
        compile_replace(
            before="ab",
            after="ab",
            regex_groups=(("y", "[0-9]"), ("x", "[0-9]")),
        )


def test_rejects_after_group_absent_from_before() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^replace after interpolates groups absent from before: y, z$",
    ):
        compile_replace(
            before="a${x}",
            after="${z}${y}",
            regex_groups=(("x", "[0-9]"), ("y", "[0-9]"), ("z", "[0-9]")),
        )


def test_rejects_groups_that_are_valid_alone_but_not_together() -> None:
    # Each ``(?P<a>x)`` compiles; using ``a`` twice redefines the group name.
    with pytest.raises(ConfigError, match="produce an invalid pattern"):
        compile_replace(before="${a}${a}", after="${a}", regex_groups=(("a", "x"),))


def test_rejects_invalid_group_regex() -> None:
    # Reported per group rather than from the assembled pattern, so the message
    # names the offending group.
    with pytest.raises(ConfigError, match=r"regex_groups\.x is not valid regex"):
        compile_replace(before="a${x}", after="a${x}", regex_groups=(("x", "[under"),))


@pytest.mark.parametrize(
    ("groups", "culprit"),
    [
        pytest.param(
            (("a", "[unclosed"), ("b", "[^!]*")),
            "a",
            id="unterminated-class",
        ),
        pytest.param((("a", "(grp"), ("b", ")x")), "a", id="unbalanced-paren"),
    ],
)
def test_rejects_a_malformed_group_masked_by_a_later_group(
    groups: tuple[tuple[str, str], ...],
    culprit: str,
) -> None:
    """Each group must be validated ALONE, not only in the assembled pattern.

    ``_build_pattern`` concatenates the groups, so a malformed one can be
    re-balanced by whatever follows it: ``[unclosed`` stays an open character
    class that swallows text until the next group closes it, and ``(grp`` is
    closed by a later ``)``. The combined regex then compiles into something
    that means nothing like what was written, while the same group alone raises.

    Real Copybara validates per group and refuses to load the config
    (``'regex_groups' includes invalid regex for key a``, exit 2), so accepting
    it here admits a ``.sky`` that cannot run there at all.
    """
    with pytest.raises(ConfigError, match=rf"regex_groups\.{culprit}"):
        compile_replace(before="${a}MID${b}", after="", regex_groups=groups)


@pytest.mark.parametrize(
    ("source", "public"),
    [
        pytest.param(
            "from acme.internal.lib import userdirs\n",
            "from widget.lib import userdirs\n",
            id="from-parent-import-leaf",
        ),
        pytest.param(
            "from acme.internal.lib.userdirs import data_dir\n",
            "from widget.lib.userdirs import data_dir\n",
            id="from-module-import-name",
        ),
        pytest.param(
            "import acme.internal.lib.userdirs\n",
            "import widget.lib.userdirs\n",
            id="import-dotted",
        ),
        pytest.param(
            'lazy_import("acme.internal.lib.userdirs")\n',
            'lazy_import("widget.lib.userdirs")\n',
            id="string-token",
        ),
        pytest.param(
            "acme.internal.lib.userdirs.data_dir()\n",
            "widget.lib.userdirs.data_dir()\n",
            id="attribute-access",
        ),
        pytest.param(
            "from acme.internal.lib import (\n    absent,\n    userdirs,\n)\n",
            "from widget.lib import (\n    absent,\n    userdirs,\n)\n",
            id="from-parent-parenthesized",
        ),
        pytest.param(
            "from acme.internal.lib import absent, userdirs\n",
            "from widget.lib import absent, userdirs\n",
            id="from-parent-second-name",
        ),
    ],
)
def test_module_replace_covers_every_import_spelling(source: str, public: str) -> None:
    """One dotted-module rule rewrites the token and the ``from parent import leaf`` form.

    Configs used to carry a separate literal rule per spelling (the dotted
    token AND ``from parent import leaf``); a spelling nobody listed shipped an
    internal import. ``compile_module_replace`` derives every form from the one
    dotted path.
    """
    template = compile_module_replace(
        before="acme.internal.lib.userdirs",
        after="widget.lib.userdirs",
    )
    assert template.apply(source) == public
    reverse = compile_module_replace(
        before="widget.lib.userdirs",
        after="acme.internal.lib.userdirs",
    )
    assert reverse.apply(public) == source


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            "from acme.internal.lib import userdirs_fixture\n",
            id="prefix-name",
        ),
        pytest.param("acme.internal.lib.userdirs_extra.x\n", id="prefix-token"),
        pytest.param("my_acme.internal.lib.userdirs\n", id="suffix-of-identifier"),
        pytest.param("from acme.internal.libx import userdirs\n", id="parent-prefix"),
    ],
)
def test_module_replace_leaves_identifier_neighbours_alone(text: str) -> None:
    template = compile_module_replace(
        before="acme.internal.lib.userdirs",
        after="widget.lib.userdirs",
    )
    assert template.apply(text) == text


def test_module_replace_across_a_leaf_rename() -> None:
    """``after`` may move the leaf under a new parent; both spellings follow."""
    template = compile_module_replace(
        before="acme.internal.custom_json",
        after="widget.custom_json",
    )
    assert (
        template.apply("from acme.internal import custom_json\n")
        == "from widget import custom_json\n"
    )
    assert (
        template.apply("from acme.internal.custom_json import decode\n")
        == "from widget.custom_json import decode\n"
    )


def test_module_replace_rejects_a_non_module_path() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^module replace before must be a module path: 'a\.user-dirs'$",
    ):
        compile_module_replace(before="a.user-dirs", after="w.x")
    with pytest.raises(
        ConfigError,
        match=r"^module replace after must be a module path: 'w\.'$",
    ):
        compile_module_replace(before="a.b", after="w.")
    with pytest.raises(
        ConfigError,
        match=r"^module replace needs a dotted path on one side: 'a' -> 'b'$",
    ):
        compile_module_replace(before="a", after="b")


# A sibling package ships under its bare name (``widget``) and is spelled
# ``acme.widget`` in source. Each pair is (source, public); forward maps the first to
# the second, and reverse maps the second back to a source that forwards to it again.
_TOP_LEVEL: Final = (
    pytest.param("from acme.widget import x\n", "from widget import x\n", id="from"),
    pytest.param(
        "from acme.widget.sub import x\n",
        "from widget.sub import x\n",
        id="from-submodule",
    ),
    pytest.param("import acme.widget\n", "import widget\n", id="import"),
    pytest.param("import acme.widget as w\n", "import widget as w\n", id="import-as"),
    pytest.param("x = acme.widget.load(y)\n", "x = widget.load(y)\n", id="attribute"),
    pytest.param(
        "    from acme.widget import x\n",
        "    from widget import x\n",
        id="indented",
    ),
    pytest.param(
        'load = lazy_import("acme.widget", "load")\n',
        'load = lazy_import("widget", "load")\n',
        id="lazy-import",
    ),
    pytest.param(
        "module = importlib.import_module('acme.widget')\n",
        "module = importlib.import_module('widget')\n",
        id="import-module",
    ),
    pytest.param(
        'spec = find_spec( "acme.widget")\n',
        'spec = find_spec( "widget")\n',
        id="find-spec",
    ),
)


@pytest.mark.parametrize(("source", "public"), _TOP_LEVEL)
def test_module_replace_renames_a_top_level_package(source: str, public: str) -> None:
    """``acme.widget`` <-> ``widget`` covers every spelling that binds the package."""
    forward = compile_module_replace(before="acme.widget", after="widget")
    reverse = compile_module_replace(before="widget", after="acme.widget")

    assert forward.apply(source) == public
    assert reverse.apply(public) == source


def test_module_replace_lifts_from_parent_import_to_a_bare_import() -> None:
    """``from acme import widget`` binds ``widget``, as public's ``import widget`` does.

    Reverse picks the dotted spelling, which binds ``acme``; its attribute uses
    follow, so the reversed source still forwards to the same public text.
    """
    forward = compile_module_replace(before="acme.widget", after="widget")
    reverse = compile_module_replace(before="widget", after="acme.widget")
    source = "from acme import widget\nwidget.load(y)\n"
    public = "import widget\nwidget.load(y)\n"

    assert forward.apply(source) == public
    assert reverse.apply(public) == "import acme.widget\nacme.widget.load(y)\n"
    assert forward.apply(reverse.apply(public)) == public


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("def through_widget_and(): ...\n", id="inside-identifier"),
        pytest.param("validate_widget_factories(root)\n", id="identifier-prefix"),
        pytest.param("my.widget.load()\n", id="attribute-of-another-name"),
        pytest.param('"""Loaded safely via widget."""\n', id="prose-sentence-end"),
        pytest.param("# Built on widget and gadget.\n", id="prose-word"),
        pytest.param("from mine import widget\n", id="another-packages-widget"),
        pytest.param("import os, widget\n", id="second-name-in-list"),
        pytest.param("widgets.load()\n", id="longer-name"),
        pytest.param('version("widget")\n', id="distribution-name"),
        pytest.param('argv = ["widget", "install"]\n', id="command-name"),
        pytest.param('config["tool"]["widget"]\n', id="table-key"),
        pytest.param('lazy_import("widget_extra")\n', id="importer-longer-name"),
    ],
)
def test_module_replace_reverse_leaves_non_import_widget_alone(text: str) -> None:
    """Reverse rewrites only spellings that resolve the package, never a word.

    ``import os, widget`` is left bare on purpose: no single rewrite keeps the
    list's other bindings, and the import refuses the bare name loudly.
    """
    reverse = compile_module_replace(before="widget", after="acme.widget")

    assert reverse.apply(text) == text


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("from acme import gadget, widget\n", id="leaf-in-a-list"),
        pytest.param("from acme import widget_extra\n", id="leaf-prefix"),
        pytest.param("my_acme.widget.load()\n", id="suffix-of-identifier"),
    ],
)
def test_module_replace_forward_leaves_unliftable_spellings_alone(text: str) -> None:
    """Forward lifts only a sole ``from acme import widget``; a list has no bare form."""
    forward = compile_module_replace(before="acme.widget", after="widget")

    assert forward.apply(text) == text


def test_module_replace_reverse_matches_from_the_name_so_longer_rules_win() -> None:
    """A vendored ``widget.lib.paths`` rule must win over the bare ``widget`` rule.

    The importer keeps the longest match at each position, so every spelling
    but bare ``import widget`` must start where a submodule rule would.
    """
    reverse = compile_module_replace(before="widget", after="acme.widget")
    text = "from widget.lib.paths import x\nimport widget.lib.paths\n"

    assert [m.start() for m in reverse.pattern.finditer(text)] == [
        text.index("widget"),
        text.index("widget", text.index("import widget")),
    ]


def test_module_replace_requires_the_bare_name_in_reverse() -> None:
    reverse = compile_module_replace(before="widget", after="acme.widget")

    assert reverse.required == "widget"


def test_module_replace_lifts_a_package_from_a_nested_parent() -> None:
    """The lifted ``from`` names the whole parent path, not its first segment."""
    forward = compile_module_replace(before="acme.internal.widget", after="widget")

    assert forward.required == "acme.internal"
    assert forward.apply("from acme.internal import widget\n") == "import widget\n"
    assert forward.apply("from acme import widget\n") == "from acme import widget\n"


def test_module_replace_skips_text_without_its_parent() -> None:
    template = compile_module_replace(before="acme.lib.userdirs", after="w.userdirs")

    assert template.required == "acme.lib"


def test_rejects_a_group_name_bound_twice() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^replace regex_groups names must be unique$",
    ):
        compile_replace(
            before="a${s}",
            after="b${s}",
            regex_groups=(("s", "[a-z]"), ("s", "[0-9]")),
        )


def test_replace_template_compiles_a_module_rename() -> None:
    template = replace_template(
        before="acme.lib.paths",
        after="pkg.lib.paths",
        regex_groups=(),
        module=True,
    )

    assert template is not None
    assert (
        template.apply("from acme.lib import paths\n") == "from pkg.lib import paths\n"
    )


def test_replace_template_compiles_regex_groups() -> None:
    template = replace_template(
        before="acme.${s}",
        after="pkg.${s}",
        regex_groups=(("s", "[a-z]+"),),
        module=False,
    )

    assert template is not None
    assert template.apply("import acme.io\n") == "import pkg.io\n"


def test_replace_template_leaves_a_literal_to_str_replace() -> None:
    assert (
        replace_template(before="a", after="b", regex_groups=(), module=False) is None
    )


def test_literal_segments_joins_the_text_between_groups() -> None:
    assert literal_segments("start${a}mid${b}end", separator="|") == "start|mid|end"
    assert literal_segments("no groups", separator="|") == "no groups"


def test_a_template_splits_into_its_literals_and_groups_alone() -> None:
    template = compile_replace(
        before="${a}${b}",
        after="x${b}${a}",
        regex_groups=(("a", "[0-9]"), ("b", "[a-z]")),
    )
    tail = compile_replace(before="${a}", after="${a}z", regex_groups=(("a", "[0-9]"),))

    assert [(token.value, token.is_group) for token in template.after_tokens] == [
        ("x", False),
        ("b", True),
        ("a", True),
    ]
    assert [(token.value, token.is_group) for token in tail.after_tokens] == [
        ("a", True),
        ("z", False),
    ]


def test_a_template_skips_text_without_its_longest_literal() -> None:
    template = compile_replace(
        before="zz${a}aaaa",
        after="${a}",
        regex_groups=(("a", "[0-9]"),),
    )

    assert template.required == "aaaa"


if __name__ == "__main__":
    from copybarista.lib.testing.runner import test_main

    test_main(__file__)
