#!/bin/sh
# ruff: noqa: EXE003, D300, D205 -- Polyglot shell/Python script.
# fmt: off
'''' 2>/dev/null #
exec uv --quiet --project "$(dirname "$0")" run --frozen --no-sync python3 -P "$0" "$@"
Validate that an exported Copybarista tree is safe to publish.

This check is intentionally narrower than the normal test suite. It catches
sync mistakes that make PRs hard to review: private fixtures, build artifacts,
virtual environments, cache directories, bytecode, nested VCS metadata, and
missing workflow files. Run it against the raw export before replacing the
public checkout, and run it again in the public repository with
`--allow-root-git`.
'''
# fmt: on

from __future__ import annotations

from pathlib import Path
from typing import cast

import argparse
import re
import sys


BLOCKED_DIR_NAMES = frozenset(
    (
        ".hg",
        ".pytest_cache",
        ".ruff_cache",
        ".svn",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "htmlcov",
    ),
)
BLOCKED_ROOT_PATHS = frozenset(("copy.bara.sky", "copy.barista.toml", "site"))
BLOCKED_EXACT_PATHS = frozenset((".github/workflows/pages.yml",))
TEXT_SCAN_NAMES = frozenset((".gitignore", ".pre-commit-config.yaml"))
TEXT_SCAN_SUFFIXES = frozenset((".md", ".mmd", ".py", ".toml", ".yaml", ".yml"))
TEXT_SCAN_SKIP_PATHS = frozenset(
    (
        "copybarista/scripts/check_release_tree.py",
        "copybarista/scripts/check_release_tree_test.py",
    ),
)


def main() -> int:
    """Run the program; return the process exit code."""
    return run()


def run(argv: list[str] | None = None) -> int:
    """Run the release-tree policy check. Return the process exit code.

    Args:
      argv: Command-line args (--root, --allow-root-git); None uses sys.argv.

    Returns:
      code: 0 if no violations found, 1 if policy errors detected.

    """
    args = _parser().parse_args(argv)
    errors = check_tree(
        root=Path(cast(str, args.root)),
        allow_root_git=cast(bool, args.allow_root_git),
    )
    if errors:
        for error in errors:
            sys.stderr.write(f"{error}\n")
        return 1
    return 0


def check_tree(*, root: Path, allow_root_git: bool = False) -> tuple[str, ...]:
    """Return release-tree policy violations.

    Args:
      root: Exported tree or public checkout root.
      allow_root_git: Whether a root-level `.git` checkout directory is allowed.

    Returns:
      errors: Human-readable policy violations.

    """
    if not root.is_dir():
        return (f"Release tree root does not exist: {root}",)
    errors: list[str] = [
        f"Missing required release path: {required}"
        for required in (
            ".github/workflows/copybarista-to-loop.yml",
            "LICENSE",
            "README.md",
            "copybarista",
            "copybarista/scripts",
            "pyproject.toml",
        )
        if not (root / required).exists()
    ]
    errors.extend(
        f"Missing required release path: one of {', '.join(group)}"
        for group in (
            (".github/workflows/ci.yml", ".github/workflows/package-validation.yml"),
        )
        if not any((root / required).exists() for required in group)
    )
    errors.extend(_content_errors(root))
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        errors.extend(_path_errors(rel=rel, allow_root_git=allow_root_git))
    return tuple(errors)


def _parser() -> argparse.ArgumentParser:
    """Build the release-tree validation CLI parser."""
    # pragma: no mutate start -- all split variants select the same description.
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n", 2)[2] if __doc__ else None,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # pragma: no mutate end
    parser.add_argument("root")
    parser.add_argument("--allow-root-git", action="store_true")
    return parser


def _path_errors(*, rel: str, allow_root_git: bool) -> tuple[str, ...]:
    """Return release-policy errors for one relative path."""
    parts = Path(rel).parts
    errors: list[str] = []
    if allow_root_git and parts and parts[0] == ".git":
        return ()
    if ".git" in parts:
        errors.append(f"VCS metadata must not be exported: {rel}")
    errors.extend(_root_path_errors(rel=rel, parts=parts))
    for part in parts:
        if part in BLOCKED_DIR_NAMES:
            errors.append(f"Generated directory must not be exported: {rel}")
            break
        if part.endswith(".egg-info"):
            errors.append(f"Build metadata must not be exported: {rel}")
            break
    if rel.endswith(".pyc"):
        errors.append(f"Python bytecode must not be exported: {rel}")
    return tuple(errors)


def _root_path_errors(*, rel: str, parts: tuple[str, ...]) -> tuple[str, ...]:
    """Return release-policy errors for root-owned files and directories."""
    errors: list[str] = []
    if parts and parts[0] == "private":
        errors.append(f"Private implementation files must not be exported: {rel}")
    if parts and parts[0] in BLOCKED_ROOT_PATHS:
        errors.append(f"Source-only release file must not be exported: {rel}")
    if rel in BLOCKED_EXACT_PATHS:
        errors.append(f"Source-only release file must not be exported: {rel}")
    if parts and parts[0] == ".coverage":
        errors.append(f"Coverage data must not be exported: {rel}")
    return tuple(errors)


def _content_errors(root: Path) -> tuple[str, ...]:
    """Return release-policy errors that require reading file contents."""
    private_sync_markers = (
        "<!-- copybarista:private-sync:start -->",
        "<!-- copybarista:private-sync:end -->",
    )
    # Patterns, not substrings, searched ignoring case: one entry covers every
    # casing a leaked name can take, so a spelling nobody enumerated cannot slip
    # past. Each bracket keeps its pattern from matching its own text, since this
    # file is itself scanned.
    blocked_text = (
        (
            r"loop[./]experimental",  # pragma: no mutate[case-insensitive] -- re.IGNORECASE.
            "monorepo path",
        ),
        (
            r"loop[./]lib",  # pragma: no mutate[case-insensitive] -- re.IGNORECASE.
            "monorepo path",
        ),
        (
            r"loop[./]copybarista",  # pragma: no mutate[case-insensitive] -- re.IGNORECASE.
            "monorepo path",
        ),
        (
            r"/User[s]/dan",  # pragma: no mutate[case-insensitive] -- re.IGNORECASE.
            "local developer path",
        ),
        (
            r"~/[l]oop",  # pragma: no mutate[case-insensitive] -- re.IGNORECASE.
            "local developer path",
        ),
        # The project's own name is public; its successor's "...2" name is not.
        (
            r"\bknow[o]p2",  # pragma: no mutate[case-insensitive] -- re.IGNORECASE.
            "private project name",
        ),
    )
    blocked_text_by_path = {
        ".gitignore": ("private/testdata",),
        # The exported pre-commit config is the repo-root one with monorepo-only
        # regions stripped by marker. A surviving marker means the strip did not
        # run, so it -- not any particular exclude line -- is what to block.
        ".pre-commit-config.yaml": ("copybarista:internal",),
        "pyproject.toml": ('"private/**"', '"private/testdata/**/*.py"'),
    }
    # Standard library only: the script runs by path from a bare checkout, where
    # neither this package nor its dependencies are importable.
    errors: list[str] = []
    for path in _content_paths(root):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(
            encoding="utf-8",  # pragma: no mutate -- Linux's default encoding is UTF-8 (PEP 538).
            errors="replace",
        )
        if any(marker in text for marker in private_sync_markers):
            errors.append(f"Private sync marker must not be exported: {rel}")
        errors.extend(
            f"{label} must not be exported: {rel}"
            for pattern, label in blocked_text
            if re.search(pattern, text, flags=re.IGNORECASE)
        )
        errors.extend(
            f"Source-only config text must not be exported: {rel}"
            for token in blocked_text_by_path.get(rel, ())
            if token in text
        )
    return tuple(errors)


def _content_paths(root: Path) -> tuple[Path, ...]:
    """Return text-like files covered by release-tree content policy."""
    paths: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root).as_posix()
        if rel in TEXT_SCAN_SKIP_PATHS:
            continue
        if path.name in TEXT_SCAN_NAMES or path.suffix in TEXT_SCAN_SUFFIXES:
            paths.append(path)
    return tuple(paths)


if __name__ == "__main__":
    raise SystemExit(main())
# vim: ft=python
