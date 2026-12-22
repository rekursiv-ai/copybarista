"""Regex-group replacement templates, mirroring Copybara's ``core.replace``.

A ``replace`` transform is two templates plus a mapping of interpolation names
to regular expressions. Literal text in a template is matched verbatim;
``${name}`` interpolations match the named group's regex on the ``before`` side
and re-emit the captured text on the ``after`` side. The same machinery runs in
both directions: reversing a transform swaps ``before`` and ``after``, so the
regex anchoring carries over symmetrically (Copybara ``Replace.reverse()``).

This is what makes a non-injective literal rewrite (e.g. a long internal
namespace collapsed to a short public package name) safely reversible: the
boundary that identifies a real module token -- not an identifier substring or
a dotfile -- is declared once in the group regex and applies to forward and
reverse alike.
"""

from __future__ import annotations

from dataclasses import dataclass

import re

from copybarista.errors import ConfigError


@dataclass(frozen=True, slots=True, kw_only=True)
class _Token:
    """One literal or interpolation segment of a template."""

    value: str
    is_group: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class ReplaceTemplate:
    """A compiled ``before`` pattern paired with its ``after`` renderer.

    Attributes:
      pattern: Compiled regex matching the ``before`` template.
      after_tokens: Parsed ``after`` template tokens, rendered per match.

    """

    pattern: re.Pattern[str]

    after_tokens: tuple[_Token, ...]

    # ``(sentinel_group, token_count)`` runs of ``after_tokens``: when set, only the
    # run whose sentinel group participated in the match is rendered. This is how
    # one compiled pattern carries two alternatives (``compile_module_replace``)
    # while ``apply``/``count`` stay a single ``re`` pass.
    alternatives: tuple[tuple[str, int], ...] = ()

    # A substring every match contains. Most files hold none of a rule's text, and
    # ``in`` rejects them far faster than the regex engine can.
    required: str = ""

    def apply(self, text: str) -> str:
        """Return ``text`` with every ``before`` match rendered as ``after``.

        Args:
          text: Text.

        Returns:
          result: The str.

        """
        return self.apply_counted(text)[0]

    def count(self, text: str) -> int:
        """Return how many non-overlapping ``before`` matches occur in ``text``.

        Args:
          text: Text.

        Returns:
          result: The int.

        """
        return self.apply_counted(text)[1]

    def apply_counted(self, text: str) -> tuple[str, int]:
        """Return ``apply(text)`` and ``count(text)`` from one regex pass.

        Args:
          text: Text.

        Returns:
          result: The rewritten text and the number of matches replaced.

        """
        if self.required not in text:
            return text, 0
        return self.pattern.subn(self.render, text)

    def render(self, match: re.Match[str]) -> str:
        """Render the ``after`` template for one ``before`` match.

        Args:
          match: A match of ``pattern``.

        Returns:
          text: The replacement for that match.

        """
        tokens = remaining = self.after_tokens
        for sentinel, count in self.alternatives:
            if match.group(sentinel) is not None:
                tokens = remaining[:count]
                break
            remaining = remaining[count:]
        return "".join(
            match.group(token.value) if token.is_group else token.value
            for token in tokens
        )


def compile_replace(
    *,
    before: str,
    after: str,
    regex_groups: tuple[tuple[str, str], ...],
) -> ReplaceTemplate:
    """Compile a replacement template pair, mirroring Copybara semantics.

    Args:
      before: Template matched against source text. Literal segments match
        verbatim; ``${name}`` interpolations match the named group's regex.
      after: Template rendered for each match. ``${name}`` interpolations
        re-emit the captured group text.
      regex_groups: Ordered ``(name, pattern)`` pairs binding interpolation
        names to regular expressions.

    Returns:
      template: Compiled template usable in either direction.

    Raises:
      ConfigError: If a group regex is invalid or a template references an
        undefined or unused interpolation name.

    """
    groups = dict(regex_groups)
    if len(groups) != len(regex_groups):
        raise ConfigError("replace regex_groups names must be unique")
    _check_group_patterns(regex_groups)
    before_tokens = _parse(before)
    after_tokens = _parse(after)
    before_names = {t.value for t in before_tokens if t.is_group}
    after_names = {t.value for t in after_tokens if t.is_group}
    undefined = (before_names | after_names) - set(groups)
    if undefined:
        raise ConfigError(
            "replace references undefined regex_groups: "
            + ", ".join(sorted(undefined)),
        )
    if after_names - before_names:
        raise ConfigError(
            "replace after interpolates groups absent from before: "
            + ", ".join(sorted(after_names - before_names)),
        )
    unused = set(groups) - before_names
    if unused:
        raise ConfigError(
            "replace regex_groups never matched by before: "
            + ", ".join(sorted(unused)),
        )
    pattern = _build_pattern(tokens=before_tokens, groups=groups)
    return ReplaceTemplate(
        pattern=pattern,
        after_tokens=after_tokens,
        required=max(
            (token.value for token in before_tokens if not token.is_group),
            key=len,
            default="",
        ),
    )


# Python spells one module two ways: the dotted token (``import a.b.c``,
# ``from a.b.c import x``, ``lazy_import("a.b.c")``, ``a.b.c.attr``) and the
# ``from a.b import c`` form. A literal rule on the dotted token misses the second,
# so every shipping config carried a hand-written twin per leaf -- and the leaf nobody
# twinned shipped a monorepo import. Deriving both from ONE dotted path removes the
# per-leaf maintenance: ``parent`` and ``leaf`` are split here and each alternative
# is anchored so an identifier that merely starts with the leaf (``userdirs_fixture``)
# or ends with the parent (``my_a.b``) is left alone.
_MODULE_PATH = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


def compile_module_replace(*, before: str, after: str) -> ReplaceTemplate:
    """Compile a module rename that covers every import spelling.

    Either side may be a bare top-level package (``widget``) when the other is
    dotted (``acme.widget``): a sibling that ships under its own name.

    Args:
      before: Source module path (``a.b.c``), or a bare package.
      after: Public module path (``x.c``), or a bare package.

    Returns:
      template: Compiled template; ``apply`` rewrites the dotted token wherever
        it stands as a whole name and the ``from a.b import c`` form, including
        ``c`` inside a comma list or a parenthesised block.

    Raises:
      ConfigError: If either side is not a module path, or neither is dotted.

    """
    for label, value in (("before", before), ("after", after)):
        if _MODULE_PATH.fullmatch(value) is None:
            raise ConfigError(
                f"module replace {label} must be a module path: {value!r}",
            )
    before_parent, _, before_leaf = before.rpartition(".")
    after_parent, _, after_leaf = after.rpartition(".")
    if not before_parent and not after_parent:
        raise ConfigError(
            f"module replace needs a dotted path on one side: {before!r} -> {after!r}",
        )
    if not before_parent:
        return _compile_bare_to_dotted(before=before, after=after)
    if not after_parent:
        return _compile_dotted_to_bare(before=before, after=after)
    # Two alternatives share one compiled pattern so ``re.sub`` walks the text once.
    # ``names`` absorbs everything between ``import`` and the leaf inside a comma
    # list or an open paren, so the leaf is matched as a whole word wherever it
    # sits in the list; a leaf that is a prefix of a longer name is not it.
    #
    # Each alternative opens on its literal, and the boundary before it is checked
    # by a lookbehind spanning the literal: ``re`` then skips to where either
    # literal's first character occurs instead of trying every position, halving a
    # priml export's regex time. ``dotted`` and ``from`` are the sentinel groups.
    escaped = re.escape(before)
    dotted = rf"(?P<dotted>{escaped})(?<![A-Za-z0-9_.]{escaped})(?![A-Za-z0-9_])"
    from_form = (
        rf"(?P<from>from)(?<![A-Za-z0-9_.]from)[ \t]+{re.escape(before_parent)}"
        rf"(?P<fg1>[ \t]+)import(?P<fg2>[ \t]+)"
        rf"(?P<fn>\([^)]*?\b|(?:[A-Za-z_][A-Za-z0-9_]*[ \t]*,[ \t]*)*)"
        rf"{re.escape(before_leaf)}(?![A-Za-z0-9_])"
    )
    # Dotted paths hold no ``${``, so each renders through the template grammar.
    dotted_after = _parse(after)
    from_after = _parse(f"from {after_parent}${{fg1}}import${{fg2}}${{fn}}{after_leaf}")
    return ReplaceTemplate(
        pattern=re.compile(f"{dotted}|{from_form}"),
        after_tokens=(*dotted_after, *from_after),
        alternatives=(("dotted", len(dotted_after)), ("from", len(from_after))),
        # Both alternatives spell the parent: ``before`` starts with it.
        required=before_parent,
    )


def replace_template(
    *,
    before: str,
    after: str,
    regex_groups: tuple[tuple[str, str], ...],
    module: bool,
) -> ReplaceTemplate | None:
    """Return the compiled template for a ``replace``, or ``None`` for a literal.

    One dispatch shared by export, reverse import, and PR-text rewriting, so a
    new replace flavour is honoured everywhere or nowhere.

    Args:
      before: Transform ``before`` text.
      after: Transform ``after`` text.
      regex_groups: Transform ``regex_groups`` bindings.
      module: Transform ``module`` flag.

    Returns:
      template: A compiled template, or ``None`` when ``str.replace`` is exact.

    """
    if module:
        return compile_module_replace(before=before, after=after)
    if regex_groups:
        return compile_replace(before=before, after=after, regex_groups=regex_groups)
    return None


def literal_segments(template: str, *, separator: str) -> str:
    """Return a template's literal text with interpolations replaced.

    Each ``${name}`` is replaced by ``separator`` so callers that reason about
    the literal skeleton -- e.g. recovering marker lines from a
    ``regex_groups`` replacement -- share this module's interpolation grammar
    instead of restating it. A second copy of the pattern would silently stop
    agreeing the moment the grammar here changed.

    Args:
      template: Template string with ${name} interpolations.
      separator: String to replace each interpolation with.

    Returns:
      skeleton: Literal segments joined by separator (no interpolation groups).

    """
    return separator.join(
        token.value for token in _parse(template) if not token.is_group
    )


def _parse(template: str) -> tuple[_Token, ...]:
    """Split a template into literal and interpolation tokens."""
    tokens: list[_Token] = []
    cursor = 0
    for match in re.finditer(r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)\}", template):
        if match.start() > cursor:
            tokens.append(
                _Token(value=template[cursor : match.start()], is_group=False),
            )
        tokens.append(_Token(value=match.group("name"), is_group=True))
        cursor = match.end()
    if cursor < len(template):
        tokens.append(_Token(value=template[cursor:], is_group=False))
    return tuple(tokens)


# Compiling only the ASSEMBLED pattern is not sufficient: the groups are concatenated,
# so a malformed one can be re-balanced by whatever follows it. ``[unclosed`` stays an
# open character class that swallows text until a later group closes it, and ``(grp`` is
# closed by a later ``)`` -- both compile as a pair while each raises alone, yielding a
# regex that means nothing like what was written. Copybara validates per group and
# refuses to load the config, so a masked group here admits a ``.sky`` that cannot run
# there.
def _check_group_patterns(regex_groups: tuple[tuple[str, str], ...]) -> None:
    """Reject a group whose regex is invalid on its own."""
    for name, pattern in regex_groups:
        try:
            re.compile(pattern)
        except re.error as err:
            raise ConfigError(
                f"replace regex_groups.{name} is not valid regex: {pattern}",
            ) from err


def _build_pattern(
    *,
    tokens: tuple[_Token, ...],
    groups: dict[str, str],
) -> re.Pattern[str]:
    """Compile a ``before`` token sequence into a single regex."""
    parts: list[str] = []
    for token in tokens:
        if token.is_group:
            parts.append(f"(?P<{token.value}>{groups[token.value]})")
        else:
            parts.append(re.escape(token.value))
    try:
        return re.compile("".join(parts))
    except re.error as err:
        raise ConfigError(
            f"replace regex_groups produce an invalid pattern: {err}",
        ) from err


# ``acme.widget`` -> ``widget``. The dotted token is rewritten wherever it stands, and a
# sole ``from acme import widget`` -- which binds ``widget`` -- becomes ``import
# widget``, which binds the same name. A list such as ``from acme import a, widget``
# has no single bare spelling, so it is left for the leak check to report.
def _compile_dotted_to_bare(*, before: str, after: str) -> ReplaceTemplate:
    """Compile a rename of a dotted module to a bare top-level package."""
    parent, _, leaf = before.rpartition(".")
    escaped = re.escape(before)
    dotted = rf"(?P<dotted>{escaped})(?<![A-Za-z0-9_.]{escaped})(?![A-Za-z0-9_])"
    from_form = (
        rf"(?P<from>from)(?<![A-Za-z0-9_.]from)[ \t]+{re.escape(parent)}"
        rf"[ \t]+import(?P<gap>[ \t]+){re.escape(leaf)}(?![A-Za-z0-9_]|[ \t]*,)"
    )
    dotted_after = _parse(after)
    from_after = _parse(f"import${{gap}}{after}")
    return ReplaceTemplate(
        pattern=re.compile(f"{dotted}|{from_form}"),
        after_tokens=(*dotted_after, *from_after),
        alternatives=(("dotted", len(dotted_after)), ("from", len(from_after))),
        required=parent,
    )


# ``widget`` -> ``acme.widget``. A bare name is also an English word, a distribution
# name, a command, and a table key, so only the spellings that resolve the package are
# rewritten: the name an ``import`` or ``from`` statement opens with, an attribute or
# submodule access (``widget.load``), and the quoted target of an import call
# (``lazy_import("widget", ...)``). Prose such as "loaded via widget.", an identifier
# such as ``through_widget``, and ``version("widget")`` stay put. ``import widget``
# becomes ``import acme.widget``, binding ``acme``, so its attribute uses -- rewritten
# too -- still resolve. A bare name later in an import list stays bare, and the import
# refuses it by name.
def _compile_bare_to_dotted(*, before: str, after: str) -> ReplaceTemplate:
    """Compile a rename of a bare top-level package to a dotted module."""
    escaped = re.escape(before)
    # Every alternative but bare ``import widget`` starts at the name, so a more
    # specific rule (``widget.lib.paths``) matching from the same position outlasts
    # this one in the importer's longest-match pass. Bare ``import widget`` is anchored
    # at the line start: the ``import`` inside ``from mine import widget`` names
    # another package's member, and no longer rule can match a bare name there.
    bare = (
        rf"(?P<bare>^(?P<indent>[ \t]*)import(?P<gap>[ \t]+))"
        rf"{escaped}(?![A-Za-z0-9_.])"
    )
    # ``widget.load`` or ``from widget.sub``; then the ``widget`` of ``from widget
    # import``, which a formatted file writes with single spaces.
    access = (
        rf"(?P<access>(?<![A-Za-z0-9_.]){escaped})"
        rf"(?:(?=\.[A-Za-z_])|(?<=from {escaped})(?= import(?![A-Za-z0-9_])))"
    )
    call = (
        r"(?P<call>(?<![A-Za-z0-9_])(?:lazy_import|import_module|find_spec)"
        rf"\([ \t]*(?P<quote>[\"'])){escaped}(?=(?P=quote))"
    )
    bare_after = _parse(f"${{indent}}import${{gap}}{after}")
    access_after = _parse(after)
    call_after = _parse(f"${{call}}{after}")
    return ReplaceTemplate(
        pattern=re.compile(f"{bare}|{access}|{call}", flags=re.MULTILINE),
        after_tokens=(*bare_after, *access_after, *call_after),
        alternatives=(
            ("bare", len(bare_after)),
            ("access", len(access_after)),
            ("call", len(call_after)),
        ),
        required=before,
    )
