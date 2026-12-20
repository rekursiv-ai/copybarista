"""Generate and validate reusable package sync scaffolding."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast, override

import hashlib
import json
import re
import shlex
import tomllib

from treekle import from_plain

import yaml

from copybarista.action_pins import GITHUB_ACTION_PINS, action_ref
from copybarista.config import load_config
from copybarista.errors import ConfigError
from copybarista.globs import GlobSet
from copybarista.lib.yaml import parse
from copybarista.pyproject import pyproject_inputs
from copybarista.scripts.sync_import_change import (
    CONTROL_CHAR_BOUND,
    valid_git_branch_name,
)


if TYPE_CHECKING:
    from collections.abc import Callable


# Copybarista control files that must be excluded from every export selection.
# Unlike Python build artifacts (which the export applies by default via
# `config.DEFAULT_PYTHON_EXCLUDES`), these are not covered by that default, so a
# generated config must list them explicitly and `check_sync_config` enforces it.
CONTROL_EXCLUDES: Final = (
    "copy.bara.sky",
    "copy.barista.toml",
    "copybarista.sync.toml",
)
NPM_WORKFLOW_FILENAME: Final = "publish-npm.yml"
# Ends the export workflow's public CI job name; a sibling's export waits for every
# other job of the run, so renaming it would hold siblings through CI again.
PUBLIC_CI_JOB_SUFFIX: Final = " public CI"
CI_COMMANDS: Final = (
    # Compiled here, not on first import: pytest's `error` filter otherwise turns a
    # dependency's SyntaxWarning (torchao 0.18's docstring) into a collection error.
    "uv sync --frozen --all-groups --compile-bytecode",
    # The sync above is the only one. A git dependency tagged after the lock builds
    # a version the lock does not name, so every hook's `uv run` reinstalled it while
    # parallel hooks imported it: "No module named codedoctor" (sagent, 2026-12-20).
    (
        "UV_NO_SYNC=1 SKIP=ty-check,pyrefly-check uv run pre-commit run --all-files "
        "--hook-stage pre-commit"
    ),
    (
        "UV_NO_SYNC=1 SKIP=pytest-global,pytest-slow-global,pytest-ci-smoke-global,"
        "pytest-integration-global uv run pre-commit run --all-files "
        "--hook-stage pre-push"
    ),
)
"""What every public package's CI runs, and the import gate with it.

The same for every package: a check one package needs is a test in that
package, which these run. Per-package command lists drifted apart, and the
gates ran them differently from CI, so a command that passed the export failed
every public PR. The per-file ty and pyrefly hooks are skipped because the
pre-push stage runs a stronger form of each. The tests run once, in the commit
stage's ``pytest`` hook: ``--all-files`` spools every test, which runs every
runnable tier measured per test, and ``coverage-floor`` reads that run. So the
pre-push stage skips its pytest tiers, which would run the same tests again.
"""
DEFAULT_SYNC_USER_NAME: Final = "copybarista"
DEFAULT_SYNC_USER_EMAIL: Final = "copybarista@example.com"
DEFAULT_VALIDATION_PYTHON_VERSIONS: Final = ("3.12",)
"""The interpreter every PUBLISHED package is validated against.

Deliberately NOT the monorepo's own version. The two are chosen for opposite
reasons and must not be unified:

- **Public packages target 3.12** -- the oldest interpreter they support -- so
  validation fails here rather than in a user's environment. Every package's
  ``requires-python`` says ``>=3.12``, so anything newer would leave the floor
  untested and let 3.13+-only syntax ship.
- **The monorepo runs 3.14**, because it is a private worktree with no
  downstream installers and takes new language features immediately.

A generated workflow that pins anything else has drifted; ``check_sync_config``
rejects the mismatch rather than letting the two silently diverge.
"""

CHECKOUT_PYTHON_VERSION: Final = "3.14"
"""The interpreter a public checkout's ``.python-version`` pins uv to.

Without it uv picks the newest Python installed, which can be one some
dependency has no wheels for yet. ``requires-python`` keeps its open upper
bound, so installs from PyPI and ``uv sync --python 3.12`` still reach the
floor; every generated workflow passes its version to setup-uv, which outranks
the pin.
"""


# System (apt) packages installed before both public package validation and
# repo-to-loop import validation. Both workflows run the same test suite, so
# they MUST provision the same system tools; rendering this single setting into
# both generated workflows keeps their environments aligned by construction.
DEFAULT_SYSTEM_PACKAGES: Final = ("ripgrep", "fd-find")

# The PostgreSQL major a generated workflow installs from PGDG when a package
# lists ``postgresql`` in ``system_packages``. Mirrors PG_MAJOR in
# ops/github/shared/install-postgres.sh, which every monorepo provisioner
# runs; the two are pinned together by ops/github/ci_image_test.py. The public
# workflow cannot run that script (the public repo has no ops/ tree), so the
# value is restated here and the test keeps them in step.
PG_MAJOR: Final = "18"


@dataclass(frozen=True, slots=True, kw_only=True)
class SyncSettings:
    """Reusable sync settings for one package.

    Attributes:
      package_name: Package identifier used for config and branch defaults.
      sync_label: Human-readable package name used in PR text.
      source_root: Source repository path exported as the public tree.
      public_repo: Public repository in ``owner/name`` form.
      source_repo: Source repository in ``owner/name`` form.
      copybarista_project_path: Source path containing the Copybarista project.
      release_check_script: Optional project-relative release tree checker.
      forbidden_pr_text: Public PR title/body terms rejected before export.
      export_watch_paths: Additional source-repository paths that trigger export.
      validation_python_versions: Python versions used by public package validation.
      system_packages: apt packages installed before BOTH validation workflows.
          Both run the same test suite, so the same tools must be present in
          each; one setting renders into both workflows to prevent env drift.
      sync_user_name: Commit author name for generated sync commits.
      sync_user_email: Commit author email for generated sync commits.
      sync_token_login: GitHub login that must own the sync token.
      sync_app_slug: Expected GitHub App slug; empty uses personal tokens.
      export_branch_prefix: Optional loop-to-repo (export) branch prefix.
      import_branch_prefix: Optional repo-to-loop (import) branch prefix.
      pr_default_title: Default public PR title when commit metadata is absent.
      pr_default_body: Default public PR body when commit metadata is absent.
      require_pr_metadata: Whether exports fail when no metadata is replayed.
      pr_metadata_source: Source of PR metadata. Currently commit_messages only.
      replay_bootstrap_base: Optional source revision for one-time migrations.
      replay_bootstrap_base_comment: Lines explaining WHY that revision was
        chosen, rendered above the env var in the generated workflow.
      publish_source_rev: Whether public markers may include raw source SHAs.
      python_package: Whether the tree is a Python package. Any other tree, such
          as a static site, writes its own ``package-validation.yml`` (the public
          CI the export waits on) and gets no import workflow, since an import
          validates with the Python ``CI_COMMANDS``.
      refresh_public_lockfile: Whether export runs generate a public uv.lock.
      skip_source_validation: Whether export runs skip source-side validation.
      npm_packages: Public-repository directories of npm packages the generated
          ``publish-npm.yml`` publishes with provenance. Empty leaves the npm
          workflow out, so a package that sets none renders what it always did.
      npm_build_commands: Commands that workflow runs before publishing, such as
          the step that copies a launcher into each package.

    """

    package_name: str
    sync_label: str
    source_root: str
    public_repo: str
    source_repo: str
    copybarista_project_path: str
    forbidden_pr_text: tuple[str, ...]
    export_watch_paths: tuple[str, ...] = ()
    release_check_script: str = ""
    validation_python_versions: tuple[str, ...] = DEFAULT_VALIDATION_PYTHON_VERSIONS
    system_packages: tuple[str, ...] = DEFAULT_SYSTEM_PACKAGES
    sync_user_name: str = DEFAULT_SYNC_USER_NAME
    sync_user_email: str = DEFAULT_SYNC_USER_EMAIL
    sync_token_login: str = ""
    sync_app_slug: str = ""
    export_branch_prefix: str = ""
    import_branch_prefix: str = ""
    pr_default_title: str = ""
    pr_default_body: str = ""
    require_pr_metadata: bool = False
    pr_metadata_source: str = "commit_messages"
    replay_bootstrap_base: str = ""
    replay_bootstrap_base_comment: tuple[str, ...] = ()
    publish_source_rev: bool = False
    python_package: bool = True
    refresh_public_lockfile: bool = False
    skip_source_validation: bool = False
    npm_packages: tuple[str, ...] = ()
    npm_build_commands: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Fill derived PR text defaults."""
        if not self.pr_default_title:
            object.__setattr__(
                self,
                "pr_default_title",
                f"Update {self.sync_label} export",
            )
        if not self.pr_default_body:
            object.__setattr__(
                self,
                "pr_default_body",
                f"Updates the generated {self.sync_label} public repository export.",
            )

    @property
    def branch_slug(self) -> str:
        """Return the namespace used for generated sync branches."""
        return _branch_slug(self.package_name)

    @property
    def export_prefix(self) -> str:
        """Return the loop-to-repo (export) branch prefix."""
        return self.export_branch_prefix or f"{self.branch_slug}/export/"

    @property
    def import_prefix(self) -> str:
        """Return the repo-to-loop (import) branch prefix; empty with no import."""
        # Empty turns off the export's guard against reverting unimported public
        # work. With no import workflow nothing is ever imported, so the guard
        # would block the first export and every one after it.
        return (
            self.import_branch_prefix or f"{self.branch_slug}/import/"
            if self.python_package
            else ""
        )


def _branch_slug(value: str) -> str:
    """Return the generated branch slug for a package name."""
    slug = "".join(char if char.isalnum() else "-" for char in value.casefold()).strip(
        "-",
    )
    if not slug:
        raise ConfigError(
            "sync.package_name must contain at least one alphanumeric character.",
        )
    return slug


def load_sync_settings(path: Path) -> SyncSettings:
    """Load and validate package sync settings from TOML.

    Args:
      path: Path to ``copybarista.sync.toml``.

    Returns:
      settings: Validated sync settings.

    Raises:
      ConfigError: If the TOML is malformed or sync settings are invalid.

    """
    try:
        raw = from_plain(
            tomllib.loads(path.read_text(encoding="utf-8")),
            dict[str, object],
        )
    except tomllib.TOMLDecodeError as err:
        raise ConfigError(f"Cannot read sync config {path}: {err}") from err
    sync = _ReadKeys(
        from_plain(raw.get("sync"), dict[str, object], default=dict[str, object]()),
    )
    pull_request = from_plain(
        raw.get("pull_request"),
        dict[str, object],
        default=dict[str, object](),
    )
    settings = SyncSettings(
        package_name=_required_str(sync, "package_name"),
        sync_label=_required_str(sync, "sync_label"),
        source_root=_required_str(sync, "source_root"),
        public_repo=_required_str(sync, "public_repo"),
        source_repo=_required_str(sync, "source_repo"),
        copybarista_project_path=_required_str(sync, "copybarista_project_path"),
        release_check_script=_optional_str(sync, "release_check_script", default=""),
        forbidden_pr_text=_required_str_tuple(sync, "forbidden_pr_text"),
        export_watch_paths=_optional_str_tuple(sync, "export_watch_paths", default=()),
        validation_python_versions=_optional_str_tuple(
            sync,
            "validation_python_versions",
            default=DEFAULT_VALIDATION_PYTHON_VERSIONS,
        ),
        system_packages=_optional_str_tuple(
            sync,
            "system_packages",
            default=DEFAULT_SYSTEM_PACKAGES,
        ),
        python_package=_optional_sync_bool(sync, "python_package", default=True),
        refresh_public_lockfile=_optional_sync_bool(
            sync,
            "refresh_public_lockfile",
            default=False,
        ),
        skip_source_validation=_optional_sync_bool(
            sync,
            "skip_source_validation",
            default=False,
        ),
        npm_packages=_optional_str_tuple(sync, "npm_packages", default=()),
        npm_build_commands=_optional_str_tuple(sync, "npm_build_commands", default=()),
        sync_user_name=_optional_str(
            sync,
            "sync_user_name",
            default=DEFAULT_SYNC_USER_NAME,
        ),
        sync_user_email=_optional_str(
            sync,
            "sync_user_email",
            default=DEFAULT_SYNC_USER_EMAIL,
        ),
        sync_token_login=_optional_str(sync, "sync_token_login", default=""),
        sync_app_slug=_optional_str(sync, "sync_app_slug", default=""),
        export_branch_prefix=_optional_str(sync, "export_branch_prefix", default=""),
        import_branch_prefix=_optional_str(sync, "import_branch_prefix", default=""),
        pr_default_title=_optional_pr_str(pull_request, "default_title", default=""),
        pr_default_body=_optional_pr_str(pull_request, "default_body", default=""),
        require_pr_metadata=_optional_pr_bool(
            pull_request,
            "require_pr_metadata",
            default=False,
        ),
        pr_metadata_source=_optional_pr_str(
            pull_request,
            "metadata_source",
            default="commit_messages",
        ),
        replay_bootstrap_base=_optional_pr_str(
            pull_request,
            "replay_bootstrap_base",
            default="",
        ),
        replay_bootstrap_base_comment=_optional_str_tuple(
            pull_request,
            "replay_bootstrap_base_comment",
            default=(),
        ),
        publish_source_rev=_optional_pr_bool(
            pull_request,
            "publish_source_rev",
            default=False,
        ),
    )
    # An ignored key reads as a setting that takes effect: a leftover
    # ``validation_commands`` would look like it still chose the package's CI.
    unknown = sorted(sync.keys() - sync.read)
    if unknown:
        raise ConfigError(f"copybarista.sync.toml sync.{unknown[0]} is not a setting.")
    _validate_settings(settings)
    return settings


def write_sync_scaffold(
    *,
    root: Path,
    settings: SyncSettings,
    force: bool = False,
) -> list[Path]:
    """Write reusable package sync scaffolding into a package root.

    Args:
      root: Package root where sync files are written.
      settings: Sync settings used to render generated files.
      force: Whether to overwrite existing sync files.

    Returns:
      paths: Paths written by the scaffold generator.

    Raises:
      ConfigError: If settings are invalid or files exist without ``force``.

    """
    _validate_settings(settings)
    files = {
        root / "copy.barista.toml": copy_barista_toml(settings),
        root / "copybarista.sync.toml": sync_toml(settings),
        **(
            {root / ".python-version": f"{CHECKOUT_PYTHON_VERSION}\n"}
            if settings.python_package
            else {}
        ),
        **{
            root / ".github" / "workflows" / name: text
            for name, text in public_workflows(settings).items()
        },
    }
    existing = [str(path.relative_to(root)) for path in files if path.exists()]
    if existing and not force:
        raise ConfigError(
            "Refusing to overwrite existing sync files: " + ", ".join(existing),
        )
    written: list[Path] = []
    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        # A test cannot change the process locale, so it cannot tell "UTF-8" or
        # the default encoding from "utf-8".
        path.write_text(content, encoding="utf-8")  # pragma: no mutate -- Locale fixed.
        written.append(path)
    return written


def check_sync_config(*, root: Path) -> None:
    """Validate that reusable sync scaffolding is present and consistent.

    Args:
      root: Package root containing generated sync files.

    Raises:
      ConfigError: If required files are missing or inconsistent.

    """
    sync_toml_path = root / "copybarista.sync.toml"
    barista_toml_path = root / "copy.barista.toml"
    toml_missing = [
        str(path.relative_to(root))
        for path in (barista_toml_path, sync_toml_path)
        if not path.exists()
    ]
    if toml_missing:
        raise ConfigError("Missing sync files: " + ", ".join(toml_missing))
    settings = load_sync_settings(sync_toml_path)
    missing = [
        str(path.relative_to(root))
        for path in _required_paths(root, settings)
        if not path.exists()
    ]
    if missing:
        raise ConfigError("Missing sync files: " + ", ".join(missing))
    config = load_config(barista_toml_path)
    # Managed configs opt into the shared Python-artifact default rather than
    # enumerating caches/venvs; without it the export would leak them.
    if not config.files.use_default_python_excludes:
        raise ConfigError(
            "copy.barista.toml [files] must set use_default_python_excludes = true.",
        )
    # The copybarista control files are not covered by the default set, so they
    # must still appear in the selection's exclude list.
    for path in CONTROL_EXCLUDES:
        if path not in config.files.exclude:
            raise ConfigError(f"copy.barista.toml must exclude {path}.")
    if not config.leak_check.forbidden_path:
        raise ConfigError("copy.barista.toml must define forbidden path leak checks.")
    if settings.python_package:
        _validate_python_pin(public_root(root))
        _validate_import_workflow_yaml(
            workflow_text=(
                workflow_dir(root) / import_workflow_filename(settings)
            ).read_text(encoding="utf-8"),
            settings=settings,
        )
        _assert_generated(
            name="package-validation.yml",
            workflow_text=(workflow_dir(root) / "package-validation.yml").read_text(
                encoding="utf-8",
            ),
            expected=package_validation_workflow(settings),
        )
    if settings.npm_packages:
        _assert_generated(
            name=NPM_WORKFLOW_FILENAME,
            workflow_text=(workflow_dir(root) / NPM_WORKFLOW_FILENAME).read_text(
                encoding="utf-8",
            ),
            expected=publish_npm_workflow(settings),
        )


def copy_barista_toml(settings: SyncSettings) -> str:
    """Return a baseline Copybarista export config.

    Args:
      settings: Sync settings used to render the export config.

    Returns:
      toml: Rendered ``copy.barista.toml`` contents.

    """
    excludes = "\n".join(f"  {_toml_str(path)}," for path in CONTROL_EXCLUDES)
    return _render_template(
        "copy.barista.toml.tmpl",
        {
            "PACKAGE_NAME": _toml_str(settings.package_name),
            "SOURCE_ROOT": _toml_str(settings.source_root),
            "EXCLUDES": excludes,
        },
    )


def sync_toml(settings: SyncSettings) -> str:
    """Return package sync metadata consumed by workflows and docs.

    Args:
      settings: Sync settings used to render sync metadata.

    Returns:
      toml: Rendered ``copybarista.sync.toml`` contents.

    Raises:
      ConfigError: If settings are invalid.

    """
    _validate_settings(settings)
    forbidden = "\n".join(
        f"  {_toml_str(term)}," for term in settings.forbidden_pr_text
    )
    export_watch_paths = "\n".join(
        f"  {_toml_str(path)}," for path in settings.export_watch_paths
    )
    python_versions = "\n".join(
        f"  {_toml_str(version)}," for version in settings.validation_python_versions
    )
    npm_packages = "\n".join(f"  {_toml_str(path)}," for path in settings.npm_packages)
    npm_build_commands = "\n".join(
        f"  {_toml_str(command)}," for command in settings.npm_build_commands
    )
    packages = "\n".join(
        f"  {_toml_str(package)}," for package in settings.system_packages
    )
    replay_comment = "\n".join(
        f"  {_toml_str(line)}," for line in settings.replay_bootstrap_base_comment
    )
    return _render_template(
        "copybarista.sync.toml.tmpl",
        {
            "PACKAGE_NAME": _toml_str(settings.package_name),
            "SYNC_LABEL": _toml_str(settings.sync_label),
            "SYNC_USER_NAME": _toml_str(settings.sync_user_name),
            "SYNC_USER_EMAIL": _toml_str(settings.sync_user_email),
            "SYNC_AUTH_SETTING": (
                f"sync_app_slug = {_toml_str(settings.sync_app_slug)}\n"
                if settings.sync_app_slug
                else f"sync_token_login = {_toml_str(settings.sync_token_login)}\n"
            ),
            "SOURCE_ROOT": _toml_str(settings.source_root),
            "PUBLIC_REPO": _toml_str(settings.public_repo),
            "SOURCE_REPO": _toml_str(settings.source_repo),
            "COPYBARISTA_PROJECT_PATH": _toml_str(settings.copybarista_project_path),
            "RELEASE_CHECK_SCRIPT": _toml_str(settings.release_check_script),
            # The RAW field, not the ``export_prefix``/``import_prefix``
            # properties: those fall back to a value derived from the package
            # name, so writing the resolved string freezes today's name into
            # the config and a later rename would leave the prefix behind.
            "EXPORT_BRANCH_PREFIX": _toml_str(settings.export_branch_prefix),
            "IMPORT_BRANCH_PREFIX": _toml_str(settings.import_branch_prefix),
            "PR_DEFAULT_TITLE": _toml_str(settings.pr_default_title),
            "PR_DEFAULT_BODY": _toml_str(settings.pr_default_body),
            "REQUIRE_PR_METADATA": _toml_bool(settings.require_pr_metadata),
            "PR_METADATA_SOURCE": _toml_str(settings.pr_metadata_source),
            "REPLAY_BOOTSTRAP_BASE": _toml_str(settings.replay_bootstrap_base),
            "PUBLISH_SOURCE_REV": _toml_bool(settings.publish_source_rev),
            "PYTHON_PACKAGE": _toml_bool(settings.python_package),
            "REFRESH_PUBLIC_LOCKFILE": _toml_bool(settings.refresh_public_lockfile),
            "SKIP_SOURCE_VALIDATION": _toml_bool(settings.skip_source_validation),
            "NPM_PACKAGES": npm_packages,
            "NPM_BUILD_COMMANDS": npm_build_commands,
            "SYSTEM_PACKAGES": packages,
            "REPLAY_BOOTSTRAP_BASE_COMMENT": replay_comment,
            "FORBIDDEN_PR_TEXT": forbidden,
            "EXPORT_WATCH_PATHS": export_watch_paths,
            "VALIDATION_PYTHON_VERSIONS": python_versions,
        },
    )


def package_validation_workflow(settings: SyncSettings) -> str:
    """Return the public package validation workflow.

    Args:
      settings: Sync settings used to render validation commands.

    Returns:
      yaml_text: Rendered GitHub Actions workflow contents.

    Raises:
      ConfigError: If settings are invalid.

    """
    _validate_settings(settings)
    python_setup = (
        f"          python-version: {_yaml_str(settings.validation_python_versions[0])}"
        if len(settings.validation_python_versions) == 1
        else "          python-version: ${{ matrix.python-version }}"
    )
    strategy = ""
    if len(settings.validation_python_versions) > 1:
        python_versions = ", ".join(
            _yaml_str(version) for version in settings.validation_python_versions
        )
        strategy = "\n".join(
            (
                "    strategy:",
                "      matrix:",
                f"        python-version: [{python_versions}]",
                "",
            ),
        )
    return _render_template(
        "package-validation.yml.tmpl",
        {
            "STRATEGY": strategy,
            "PYTHON_SETUP": python_setup,
            "SYSTEM_DEPS": _system_deps_step(settings.system_packages, guarded=False),
            "CI_COMMANDS": "\n".join(f"          {command}" for command in CI_COMMANDS),
        },
    )


def publish_npm_workflow(settings: SyncSettings) -> str:
    """Return the public workflow that publishes the npm packages.

    Args:
      settings: Sync settings naming ``npm_packages`` and their build commands.

    Returns:
      yaml_text: Rendered GitHub Actions workflow contents.

    Raises:
      ConfigError: If settings are invalid or name no npm package.

    """
    _validate_settings(settings)
    if not settings.npm_packages:
        raise ConfigError("sync.npm_packages must name a package to publish to npm.")
    commands = "\n".join(
        f"          {command}" for command in settings.npm_build_commands
    )
    return _render_template(
        "publish-npm.yml.tmpl",
        {
            "BUILD_STEP": (
                f"      - name: Build packages\n        run: |\n{commands}\n"
                if commands
                else ""
            ),
            "PACKAGES": " ".join(settings.npm_packages),
        },
    )


# The one list of what is generated: the scaffold and ``write-public-workflows`` each
# kept their own, so a workflow added to one would go missing from the other.
def public_workflows(settings: SyncSettings) -> dict[str, str]:
    """Return each generated public workflow's text, keyed by its file name.

    Args:
      settings: Sync settings used to render the workflows.

    Returns:
      workflows: The Python package's validation and import workflows, plus the
        npm workflow when ``npm_packages`` asks for one.

    """
    return {
        **(
            {
                "package-validation.yml": package_validation_workflow(settings),
                import_workflow_filename(settings): import_workflow(settings),
            }
            if settings.python_package
            else {}
        ),
        **(
            {NPM_WORKFLOW_FILENAME: publish_npm_workflow(settings)}
            if settings.npm_packages
            else {}
        ),
    }


def export_inputs(
    settings: SyncSettings,
    *,
    config_path: Path,
    source_ref: Path,
) -> tuple[str, ...]:
    """Return every source-checkout path a package's export reads.

    Args:
      settings: The package's sync settings.
      config_path: The package's ``copy.barista.toml``.
      source_ref: Source checkout root.

    Returns:
      paths: Each ``[[files.copy]]`` source (a directory as ``<dir>/**``), every
        file the shipped ``pyproject.toml`` renders from, and the lock a refresh
        seeds from.

    """
    return (
        *(
            f"{file_copy.source}/**"
            if (source_ref / file_copy.source).is_dir()
            else file_copy.source
            for file_copy in load_config(config_path).files.copy
        ),
        *pyproject_inputs(config_path, source_ref=source_ref),
        # ``sync_export_pr._refresh_public_lockfile`` seeds the public lock from it.
        *(("uv.lock",) if settings.refresh_public_lockfile else ()),
    )


# ``inputs`` has no default: a caller that forgot them rendered a workflow blind to
# every file the export reads outside its source root.
def export_workflow(settings: SyncSettings, *, inputs: tuple[str, ...]) -> str:
    """Return the source-repository export workflow for one package.

    Args:
      settings: Sync settings used to render the export workflow.
      inputs: Source-checkout paths and globs the export reads (``export_inputs``);
        each one no watched path already covers becomes a trigger path.

    Returns:
      yaml_text: Rendered GitHub Actions workflow contents.

    Raises:
      ConfigError: If settings are invalid.

    """
    _validate_settings(settings)
    watched = GlobSet(
        include=(
            f"{settings.source_root}/**",
            *(path for path in settings.export_watch_paths if not path.startswith("#")),
        ),
    )
    # The export runs copybarista from this checkout, so a change to any of it can
    # change every package's export; watched, it re-exports each package that day
    # rather than at the package's next push, after its public CI has gone stale.
    unwatched = [
        path
        for path in dict.fromkeys((*inputs, f"{settings.copybarista_project_path}/**"))
        if not watched.matches(path)
    ]
    pr_replay_flags = _shell_args(_pr_replay_args(settings), indent="            ")
    release_check_arg = (
        f"            --release-check-script {_sh(settings.release_check_script)} \\\n"
        if settings.release_check_script
        else ""
    )
    skip_source_validation_arg = (
        "            --skip-source-validation \\\n"
        if settings.skip_source_validation
        else ""
    )
    forbidden = ",".join(settings.forbidden_pr_text)
    # A ``#``-prefixed entry renders as a YAML comment rather than a path, so
    # a project can explain WHY it watches a block without the explanation
    # living as a hand edit in the generated workflow.
    export_watch_paths = "".join(
        f"      {path}\n" if path.startswith("#") else f"      - {_yaml_str(path)}\n"
        for path in (*settings.export_watch_paths, *unwatched)
    )
    replay_bootstrap_base_default = (
        f" || {_github_expr_str(settings.replay_bootstrap_base)}"
        if settings.replay_bootstrap_base
        else ""
    )
    replay_bootstrap_base_comment = "".join(
        f"      # {line}\n" for line in settings.replay_bootstrap_base_comment
    )
    project_path = f"source/{settings.copybarista_project_path}"
    script_path = f"{project_path}/scripts/sync_export_pr.py"
    return _render_template(
        "internal-to-external.yml.tmpl",
        {
            "WORKFLOW_NAME": _yaml_str(f"loop→{settings.package_name}"),
            "JOB_NAME": _yaml_str(f"loop→{settings.package_name}"),
            "CI_JOB_NAME": _yaml_str(
                f"loop→{settings.package_name}{PUBLIC_CI_JOB_SUFFIX}",
            ),
            "SOURCE_ROOT_PATH": _yaml_str(f"{settings.source_root}/**"),
            "EXPORT_WATCH_PATHS": export_watch_paths,
            "PUBLIC_REPO": _yaml_str(settings.public_repo),
            "EXPORT_BRANCH": _yaml_str(f"{settings.export_prefix}main"),
            "SYNC_LABEL": _yaml_str(settings.sync_label),
            "FORBIDDEN_PR_TEXT": _yaml_str(forbidden),
            "SYNC_USER_NAME": _yaml_str(settings.sync_user_name),
            "SYNC_USER_EMAIL": _yaml_str(settings.sync_user_email),
            "SYNC_EXPORT_SCRIPT": _sh(script_path),
            "SOURCE_ROOT": _sh(settings.source_root),
            "EXPORT_BRANCH_PREFIX": _sh(settings.export_prefix),
            "IMPORT_BRANCH_PREFIX": _sh(settings.import_prefix),
            "REPLAY_BOOTSTRAP_BASE_DEFAULT": replay_bootstrap_base_default,
            "REPLAY_BOOTSTRAP_BASE_COMMENT": replay_bootstrap_base_comment,
            "PR_REPLAY_FLAGS": pr_replay_flags,
            "RELEASE_CHECK_ARG": release_check_arg,
            "SKIP_SOURCE_VALIDATION_ARG": skip_source_validation_arg,
            "PYTHON_VERSION": _yaml_str(settings.validation_python_versions[0]),
            **_sync_auth(
                settings,
                importing=False,  # pragma: no mutate[truthiness] -- Only truth is read.
            ),
        },
    )


def import_workflow(settings: SyncSettings) -> str:
    """Return the reusable public repository import workflow.

    Args:
      settings: Sync settings used to render the import workflow.

    Returns:
      yaml_text: Rendered GitHub Actions workflow contents.

    Raises:
      ConfigError: If settings are invalid.

    """
    _validate_settings(settings)
    refresh_public_lockfile_arg = (
        "            --refresh-public-lockfile \\\n"
        if settings.refresh_public_lockfile
        else ""
    )
    return _render_template(
        "external-to-internal.yml.tmpl",
        {
            "WORKFLOW_NAME": _yaml_str(f"{settings.package_name}→loop"),
            "JOB_NAME": _yaml_str(f"{settings.package_name}→loop"),
            "IMPORT_BRANCH_PREFIX": _yaml_str(settings.import_prefix),
            "SYNC_LABEL": _yaml_str(settings.sync_label),
            "SYNC_USER_NAME": _yaml_str(settings.sync_user_name),
            "SYNC_USER_EMAIL": _yaml_str(settings.sync_user_email),
            "EXPORT_PREFIX_EXPR": _github_expr_str(settings.export_prefix),
            "REFRESH_PUBLIC_LOCKFILE_ARG": refresh_public_lockfile_arg,
            "VALIDATION_COMMANDS": _shell_lines(
                [
                    part
                    for command in CI_COMMANDS
                    for part in ("--validation-command", command)
                ],
                indent="            ",
            ),
            "SYSTEM_DEPS": _system_deps_step(settings.system_packages, guarded=True),
            "PYTHON_VERSION": _yaml_str(settings.validation_python_versions[0]),
            **_sync_auth(settings, importing=True),
        },
    )


def workflow_dir(root: Path) -> Path:
    """Where ``root``'s generated public workflows live.

    Packages stage their public tree in ``.export/``, which ships verbatim to
    the public repository root, so the workflows sit at
    ``<root>/.export/.github/workflows``. A bare ``<root>/.github/workflows``
    is the shape a fresh scaffold writes before any ``.export/`` exists.

    Resolved rather than assumed: this validator looked only at the bare path
    and so rejected every one of the eight real packages, while its own tests
    passed because they only ever scaffolded a synthetic tree.

    A package may hold BOTH -- one package keeps a source-only
    ``.github/workflows/pages.yml`` beside its staged export. ``.export/`` wins
    because that is the tree that reaches the public repository; a bare
    ``.github/`` sitting alongside holds monorepo-only workflows the export
    excludes, so validating those would check files that never ship.

    Args:
      root: Package directory (contains .export or .github).

    Returns:
      result: ``.export/.github/workflows`` if it exists, else ``.github/workflows``.

    """
    return public_root(root) / ".github" / "workflows"


def public_root(root: Path) -> Path:
    """Where ``root``'s files for the public repository root live: ``workflow_dir``'s rule.

    Args:
      root: Package directory (contains .export or .github).

    Returns:
      result: ``.export`` if its workflows exist, else ``root``.

    """
    staged = root / ".export"
    return staged if (staged / ".github" / "workflows").is_dir() else root


def export_workflow_filename(settings: SyncSettings) -> str:
    """Return the monorepo-side export workflow filename for a package.

    The monorepo is the source of truth, so the loop-to-repo workflow that
    lives in the monorepo's ``.github/workflows`` reads ``loop-to-<package>``.

    Args:
      settings: Sync settings naming the package.

    Returns:
      filename: The ``loop-to-<package>.yml`` workflow filename.

    """
    return f"loop-to-{settings.package_name}.yml"


def import_workflow_filename(settings: SyncSettings) -> str:
    """Return the public-side import workflow filename for a package.

    This workflow ships in the public repository and pushes public changes back
    to the monorepo, so it reads ``<package>-to-loop``.

    Args:
      settings: Sync settings naming the package.

    Returns:
      filename: The ``<package>-to-loop.yml`` workflow filename.

    """
    return f"{settings.package_name}-to-loop.yml"


def _required_paths(root: Path, settings: SyncSettings) -> tuple[Path, ...]:
    """Return generated public sync files that must stay present."""
    workflows = workflow_dir(root)
    # The two TOML files are not listed: ``check_sync_config`` read them already.
    return (
        *(
            (
                public_root(root) / ".python-version",
                workflows / import_workflow_filename(settings),
            )
            if settings.python_package
            else ()
        ),
        # Every tree has one, generated or not: the export waits on its run.
        workflows / "package-validation.yml",
        *((workflows / NPM_WORKFLOW_FILENAME,) if settings.npm_packages else ()),
    )


def _validate_import_workflow_yaml(
    *,
    workflow_text: str,
    settings: SyncSettings,
) -> None:
    """Validate the exported repo-to-loop import workflow matches settings."""
    try:
        parsed = from_plain(
            parse(workflow_text, string_keys=False),
            dict[object, object],
        )
    except yaml.YAMLError as err:
        raise ConfigError(f"Cannot read sync workflow: {err}") from err
    workflow = parsed
    jobs = _yaml_mapping(workflow.get("jobs"), "jobs")
    job = _yaml_mapping(jobs.get("import-change"), "jobs.import-change")
    env = _yaml_mapping(job.get("env"), "jobs.import-change.env")
    expected_env = {
        "TARGET_REPO": "${{ vars.COPYBARISTA_SOURCE_REPO }}",
        "TARGET_PROJECT_PATH": "${{ vars.COPYBARISTA_TARGET_PROJECT_PATH }}",
        "COPYBARISTA_TOOL_PROJECT_PATH": "${{ vars.COPYBARISTA_TOOL_PROJECT_PATH }}",
        "COPYBARISTA_IMPORT_BRANCH_PREFIX": settings.import_prefix,
        "COPYBARISTA_SYNC_LABEL": settings.sync_label,
        "COPYBARISTA_SYNC_USER_NAME": settings.sync_user_name,
        "COPYBARISTA_SYNC_USER_EMAIL": settings.sync_user_email,
    }
    for key, expected in expected_env.items():
        if env.get(key) != expected:
            raise ConfigError(
                f"<repo>-to-loop.yml jobs.import-change.env.{key} must be {expected}.",
            )
    job_if = job.get("if", "")
    if not isinstance(job_if, str):
        raise ConfigError("<repo>-to-loop.yml jobs.import-change.if must be a string.")
    for text in (
        "github.event.pull_request.head.repo.full_name == github.repository",
        f"!startsWith(github.event.pull_request.head.ref, {_github_expr_str(settings.export_prefix)})",
    ):
        if text not in job_if:
            raise ConfigError(
                f"<repo>-to-loop.yml jobs.import-change.if must contain {text}.",
            )
    steps = _yaml_list(job.get("steps"), "jobs.import-change.steps")
    setup_step = _workflow_uses_step(steps, action_ref("actions/setup-python"))
    with_config = _yaml_mapping(
        setup_step.get("with"),
        "jobs.import-change.steps.setup-python.with",
    )
    if with_config.get("python-version") != settings.validation_python_versions[0]:
        raise ConfigError(
            "<repo>-to-loop.yml setup-python python-version must match "
            "validation_python_versions[0].",
        )
    import_step = _workflow_step_run(steps, "Import public tree into target repository")
    pr_step = _workflow_step_run(steps, "Open or update target import PR")
    for run, texts in (
        (
            import_step,
            (
                '--target-repo "$TARGET_REPO"',
                '--project-path "$TARGET_PROJECT_PATH"',
                '--branch-prefix "$COPYBARISTA_IMPORT_BRANCH_PREFIX"',
                '--sync-label "$COPYBARISTA_SYNC_LABEL"',
                "--open-pr false",
                *(
                    ("--refresh-public-lockfile",)
                    if settings.refresh_public_lockfile
                    else ()
                ),
            ),
        ),
        (
            pr_step,
            (
                '--target-repo "$TARGET_REPO"',
                '--project-path "$TARGET_PROJECT_PATH"',
                '--branch-prefix "$COPYBARISTA_IMPORT_BRANCH_PREFIX"',
                '--sync-label "$COPYBARISTA_SYNC_LABEL"',
                "--open-pr-only",
            ),
        ),
    ):
        for text in texts:
            if text not in run:
                raise ConfigError(f"<repo>-to-loop.yml must reference {text}.")
    step_text = "\n".join(str(step) for step in steps)
    for text in ("sync_import_change.py", "GH_TOKEN"):
        if text not in step_text:
            raise ConfigError(f"<repo>-to-loop.yml must reference {text}.")
    _assert_resolves_baseline_from_ledger(steps)
    _assert_installs_system_packages(steps=steps, packages=settings.system_packages)


# ``github.event.before`` is the pushed commit's parent, which equals the commit the
# source last absorbed only while every import lands. Once one fails or goes unmerged
# the parent marches on while the source stays pinned, so a parent baseline hands the
# three-way merge a wrong common ancestor and manufactures conflicts. Resolving it needs
# the ledger (the target checkout) and the helper that reads it to exist first, and the
# public checkout that consumes it to come after -- so the ORDER is checked here, not
# just the flags: a reordering silently reintroduces the parent baseline.
# The baseline covers BOTH sync directions: the target import ledger (landed imports)
# and exports on public main (which leave no ledger entry). So this requires the
# resolver to consult the public-history checkout, and pins the ORDER -- target + helper
# + public-history before the baseline step -- since a reordering silently reverts to
# the parent (or a ledger-only) baseline.
def _assert_resolves_baseline_from_ledger(steps: list[object]) -> None:
    """Assert a push import merges against the true baseline, not the parent."""
    refs_run = _workflow_step_run(steps, "Resolve public refs")
    for text in (
        "--print-synced-base",
        "--public-dir public-history",
        '--fallback-sha "${{ github.event.before }}"',
    ):
        if text not in refs_run:
            raise ConfigError(
                "<repo>-to-loop.yml step 'Resolve public refs' must resolve the "
                "push baseline from the import ledger AND public export history; "
                f"{text} is missing.",
            )
    refs = _workflow_step_index(steps, lambda step: step.get("id") == "refs")
    for name, index in (
        (
            "the target checkout holding the import ledger",
            _checkout_index(steps, "target"),
        ),
        (
            "the trusted import helper installed from it",
            _workflow_step_index(
                steps,
                lambda step: step.get("name") == "Capture trusted import helper",
            ),
        ),
        (
            "the full-depth public-history checkout the resolver walks for exports",
            _checkout_index(steps, "public-history"),
        ),
    ):
        if index > refs:
            raise ConfigError(
                f"<repo>-to-loop.yml must place {name} before the step that "
                "resolves the merge baseline.",
            )
    if _checkout_index(steps, "public-base") < refs:
        raise ConfigError(
            "<repo>-to-loop.yml must check out public-base after the step that "
            "resolves the merge baseline.",
        )


def _checkout_index(steps: list[object], path: str) -> int:
    """Return the position of the checkout writing to `path`."""
    return _workflow_step_index(
        steps,
        lambda step: (
            step.get("uses") == action_ref("actions/checkout")
            and _yaml_mapping(step.get("with"), "checkout.with").get("path") == path
        ),
    )


def _workflow_step_index(
    steps: list[object],
    predicate: Callable[[dict[str, object]], bool],
) -> int:
    """Return the position of the one step matching `predicate`."""
    matches = [
        index
        for index, step in enumerate(steps)
        if predicate(_yaml_mapping(step, f"jobs.import-change.steps[{index}]"))
    ]
    if len(matches) != 1:
        raise ConfigError(
            "<repo>-to-loop.yml must define exactly one step matching each "
            f"import ordering role; found {len(matches)}.",
        )
    return matches[0]


# This replaced a hand-listed field check (job name, python-version, the command lines,
# apt packages). Such a check only catches what its author enumerated, and the omissions
# were the whole security surface: ``on:`` triggers, ``permissions``, ``concurrency``,
# and ``runs-on`` all passed unexamined, so a hand edit granting ``contents: write`` was
# accepted. The export and import workflows were already guarded this way
# (``sync_workflow_identity_test.py``); this closes the third file.
def _assert_generated(*, name: str, workflow_text: str, expected: str) -> None:
    """Assert the workflow is byte-identical to what the generator produces."""
    if workflow_text == expected:
        return
    raise ConfigError(
        f"{name} is not what the generator produces; regenerate "
        "it with `copybarista write-public-workflows <sync_config>`.",
    )


# Both validation workflows run the same test suite, so each must provision the same
# system tools; this check fails the config if either workflow drifts from
# ``system_packages``.
def _assert_installs_system_packages(
    *,
    steps: list[object],
    packages: tuple[str, ...],
) -> None:
    """Assert a workflow's steps install every configured system package."""
    if not packages:
        return
    # Parse the install step's argv rather than substring-searching every
    # stringified step: the package name appearing in a comment, a step name,
    # or as a substring of another package used to satisfy this check with no
    # apt-get anywhere in the workflow.
    installed = shlex.split(_workflow_step_run(steps, "Install system packages"))
    for package in packages:
        # ``postgresql`` renders as the PGDG-pinned server, never the bare
        # metapackage, and ``libturbojpeg`` as its installer (see
        # ``_system_deps_step``).
        expected = {
            "postgresql": f"postgresql-{PG_MAJOR}",
            "libturbojpeg": "public-head/install-libjpeg-turbo.sh",
        }.get(package, package)
        if expected not in installed:
            raise ConfigError(
                f"<repo>-to-loop.yml must install system package {package!r} "
                "(see system_packages).",
            )


# ``workflow`` names the file in the error text: this helper serves both generated
# workflows, and hardcoding one name sent operators debugging a broken ``package-
# validation.yml`` to ``<repo>-to-loop.yml`` instead.
def _workflow_step_run(
    steps: list[object],
    name: str,
    *,
    workflow: str = "<repo>-to-loop.yml",
) -> str:
    """Return the shell script for a named workflow step."""
    for step in steps:
        step_map = _yaml_mapping(step, f"{workflow} steps.{name}")
        if step_map.get("name") == name:
            run = step_map.get("run")
            if not isinstance(run, str):
                raise ConfigError(f"{workflow} step {name} must define run.")
            return run
    raise ConfigError(f"{workflow} must define step {name}.")


def _workflow_uses_step(steps: list[object], uses: str) -> dict[str, object]:
    """Return the first workflow step using an action."""
    for step in steps:
        step_map = _yaml_mapping(step, f"workflow step {uses}")
        if step_map.get("uses") == uses:
            return step_map
    raise ConfigError(f"Workflow must define step using {uses}.")


def _yaml_mapping(value: object, name: str) -> dict[str, object]:
    """Return `value` as a YAML mapping or raise a config error."""
    if not isinstance(value, dict):
        raise ConfigError(f"<repo>-to-loop.yml {name} must be a YAML mapping.")
    return cast(dict[str, object], value)


def _yaml_list(value: object, name: str) -> list[object]:
    """Return `value` as a YAML list or raise a config error."""
    if not isinstance(value, list):
        raise ConfigError(f"<repo>-to-loop.yml {name} must be a YAML list.")
    return cast(list[object], value)


def _required_str(sync: Mapping[str, object], key: str) -> str:
    """Read a required non-empty string from the sync table."""
    value = sync.get(key, "")
    if not isinstance(value, str) or not value:
        raise ConfigError(f"copybarista.sync.toml must define sync.{key}.")
    return value


def _optional_str(sync: Mapping[str, object], key: str, *, default: str) -> str:
    """Read an optional string from the sync table."""
    value = sync.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(f"copybarista.sync.toml sync.{key} must be a string.")
    return value


def _optional_sync_bool(sync: Mapping[str, object], key: str, *, default: bool) -> bool:
    """Read an optional boolean from the sync table."""
    value = sync.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"copybarista.sync.toml sync.{key} must be a boolean.")
    return value


def _optional_pr_str(
    pull_request: Mapping[str, object],
    key: str,
    *,
    default: str,
) -> str:
    """Read an optional string from the pull_request table."""
    value = pull_request.get(key, default)
    if not isinstance(value, str):
        raise ConfigError(
            f"copybarista.sync.toml [pull_request].{key} must be a string.",
        )
    return value


def _optional_pr_bool(
    pull_request: Mapping[str, object],
    key: str,
    *,
    default: bool,
) -> bool:
    """Read an optional boolean from the pull_request table."""
    value = pull_request.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(
            f"copybarista.sync.toml [pull_request].{key} must be a boolean.",
        )
    return value


def _optional_str_tuple(
    sync: Mapping[str, object],
    key: str,
    *,
    default: tuple[str, ...],
) -> tuple[str, ...]:
    """Read an optional list of strings from the sync table."""
    if key not in sync:
        return default
    return _required_str_tuple(sync, key)


def _required_str_tuple(sync: Mapping[str, object], key: str) -> tuple[str, ...]:
    """Read a required list of strings from the sync table."""
    value = sync.get(key, [])
    if not isinstance(value, list):
        raise ConfigError(
            f"copybarista.sync.toml sync.{key} must be a list of strings.",
        )
    value = cast(list[object], value)
    if not all(isinstance(item, str) for item in value):
        raise ConfigError(
            f"copybarista.sync.toml sync.{key} must be a list of strings.",
        )
    return tuple(item for item in value if isinstance(item, str))


def _validate_settings(settings: SyncSettings) -> None:
    """Validate sync settings before writing workflow files."""
    if settings.sync_app_slug:
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", settings.sync_app_slug):
            raise ConfigError("sync.sync_app_slug must be a GitHub App slug.")
        if settings.sync_token_login:
            raise ConfigError("Set only one of sync_app_slug and sync_token_login.")
    for name, value in (
        ("package_name", settings.package_name),
        ("sync_label", settings.sync_label),
        ("sync_user_name", settings.sync_user_name),
        ("sync_user_email", settings.sync_user_email),
        ("source_root", settings.source_root),
        ("public_repo", settings.public_repo),
        ("source_repo", settings.source_repo),
        ("copybarista_project_path", settings.copybarista_project_path),
    ):
        if not value.strip():
            raise ConfigError(f"sync.{name} cannot be empty.")
    # Source validation is ruff, ty, basedpyright and pytest run on the tree.
    if not settings.python_package and not settings.skip_source_validation:
        raise ConfigError(
            "sync.python_package = false needs skip_source_validation = true: "
            "source validation runs Python tools on the tree.",
        )
    for path in settings.export_watch_paths:
        # A ``#`` entry is a rendered YAML comment, not a path to validate.
        if path.startswith("#"):
            continue
        _validate_relative_path(path, name="export_watch_paths")
    _validate_relative_path(settings.release_check_script, name="release_check_script")
    for package in settings.system_packages:
        _validate_apt_package(package, name="system_packages")
    if not settings.validation_python_versions:
        raise ConfigError("sync.validation_python_versions cannot be empty.")
    # The floor is a published contract, not a per-package preference: every
    # package declares requires-python >=3.12, so validating on anything newer
    # leaves the supported floor untested and lets 3.13+-only syntax reach
    # PyPI. A package may validate on ADDITIONAL versions, but must include
    # the floor. Without this the constant's own docstring -- "check_sync_config
    # rejects the mismatch" -- was aspirational.
    floor = DEFAULT_VALIDATION_PYTHON_VERSIONS[0]
    if floor not in settings.validation_python_versions:
        raise ConfigError(
            f"sync.validation_python_versions must include the published floor "
            f"{floor!r}; got {settings.validation_python_versions!r}.",
        )
    _validate_npm(settings)
    if not settings.pr_default_title.strip():
        raise ConfigError(
            "copybarista.sync.toml [pull_request].default_title cannot be empty.",
        )
    if not settings.pr_default_body.strip():
        raise ConfigError(
            "copybarista.sync.toml [pull_request].default_body cannot be empty.",
        )
    if settings.pr_metadata_source != "commit_messages":
        raise ConfigError(
            "copybarista.sync.toml [pull_request].metadata_source must be "
            "'commit_messages'.",
        )
    if any(ord(char) < CONTROL_CHAR_BOUND for char in settings.replay_bootstrap_base):
        raise ConfigError(
            "copybarista.sync.toml [pull_request].replay_bootstrap_base must not "
            "contain control characters.",
        )
    _validate_branch_prefix(settings.export_prefix, name="export_branch_prefix")
    _validate_branch_prefix(settings.import_prefix, name="import_branch_prefix")


# ``publish_npm_workflow`` joins the package paths into a ``for`` line and the build
# commands into a ``run:`` block of a workflow that holds the npm publish identity,
# so a path is limited to what a relative directory needs and a command to one
# executable line.
def _validate_npm(settings: SyncSettings) -> None:
    """Reject npm settings that would not survive interpolation into a workflow."""
    for path in settings.npm_packages:
        if not re.fullmatch(r"[A-Za-z0-9][\w.-]*(/[A-Za-z0-9][\w.-]*)*", path):
            raise ConfigError(
                "sync.npm_packages entries must be relative directories of "
                f"letters, digits, '.', '_', '-' and '/'; got {path!r}.",
            )
    if settings.npm_build_commands and not settings.npm_packages:
        raise ConfigError("sync.npm_build_commands needs sync.npm_packages.")
    for command in settings.npm_build_commands:
        if "\n" in command or not command.strip() or command.lstrip().startswith("#"):
            raise ConfigError(
                "sync.npm_build_commands entries must be executable single lines.",
            )


# ``_system_deps_step`` joins these straight into a workflow ``run:``, so a value like
# ``ripgrep; curl evil | sh`` renders executable shell into a workflow that ships to a
# public repository. Debian policy already limits package names to lowercase
# alphanumerics plus ``+-.``, so the safe set costs nothing.
def _validate_apt_package(value: str, *, name: str) -> None:
    """Reject apt names that would not survive interpolation into a shell line."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", value):
        raise ConfigError(
            f"sync.{name} entries must be Debian package names "
            f"([a-z0-9][a-z0-9+.-]*); got {value!r}.",
        )


def _validate_relative_path(value: str, *, name: str) -> None:
    """Reject optional paths that would escape the package checkout."""
    if not value:
        return
    path = Path(value)
    if path.is_absolute() or ".." in path.parts:
        raise ConfigError(f"sync.{name} must be a project-relative path.")
    if any(ord(char) < CONTROL_CHAR_BOUND for char in value):
        raise ConfigError(f"sync.{name} must not contain control characters.")


def _validate_branch_prefix(prefix: str, *, name: str) -> None:
    """Reject branch prefixes that can overwrite protected or arbitrary refs."""
    # ``prefix`` is never empty: an unset one derives from the package name.
    if prefix in {"main", "master"} or not valid_git_branch_name(f"{prefix}check"):
        raise ConfigError(f"sync.{name} is not a safe generated branch prefix.")


def _shell_lines(args: list[str], *, indent: str) -> str:
    """Format CLI flag pairs as a continued shell command."""
    pairs = [
        f"{indent}{_sh(args[idx])} {_sh(args[idx + 1])}"
        for idx in range(0, len(args), 2)
    ]
    return " \\\n".join(pairs)


def _shell_args(args: list[str], *, indent: str) -> str:
    """Format CLI args as continued shell command lines."""
    lines: list[str] = []
    idx = 0
    while idx < len(args):
        if (
            args[idx].startswith("--")
            and idx + 1 < len(args)
            and not args[idx + 1].startswith("--")
        ):
            lines.append(f"{indent}{_sh(args[idx])} {_sh(args[idx + 1])}")
            idx += 2
        else:
            lines.append(f"{indent}{_sh(args[idx])}")
            idx += 1
    return " \\\n".join(lines)


def _pr_replay_args(settings: SyncSettings) -> list[str]:
    """Return source export script flags for PR replay settings."""
    args = [
        "--pr-scope",
        settings.package_name,
        "--pr-default-title",
        settings.pr_default_title,
        "--pr-default-body",
        settings.pr_default_body,
    ]
    if settings.require_pr_metadata:
        args.append("--require-pr-metadata")
    if settings.publish_source_rev:
        args.append("--publish-source-rev")
    if settings.refresh_public_lockfile:
        args.append("--refresh-public-lockfile")
    return args


def _toml_str(value: str) -> str:
    """Return a TOML-compatible quoted string."""
    return json.dumps(value)


def _toml_bool(value: bool) -> str:
    """Return a TOML-compatible boolean."""
    return "true" if value else "false"


def _yaml_str(value: str) -> str:
    """Return a YAML double-quoted string, keeping printable non-ASCII readable."""
    # JSON escapes only C0 controls, ``"`` and ``\``; YAML also rejects raw DEL
    # and C1 controls and treats raw U+0085/U+2028/U+2029 as line breaks.
    return re.sub(
        "[^\x20-\x7e\xa0-\u2027\u202a-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]",
        lambda match: f"\\u{ord(match[0]):04x}",
        json.dumps(value, ensure_ascii=False),
    )


def _github_expr_str(value: str) -> str:
    """Return a single-quoted GitHub expression string literal."""
    return "'" + value.replace("'", "''") + "'"


def _sh(value: str) -> str:
    """Return a shell-quoted argument."""
    return shlex.quote(value)


# Both the public package-validation workflow and the repo-to-loop import workflow
# run the same test suite and therefore need the same system tools. Rendering this
# single step into both keeps their environments aligned.
def _uses_placeholders() -> dict[str, str]:
    """Render keys for each pinned action, e.g. ``USES_SETUP_PYTHON``."""
    return {
        f"USES_{_action_token(action)}": pin.uses
        for action, pin in GITHUB_ACTION_PINS.items()
    }


def _action_token(action: str) -> str:
    """Return the placeholder suffix for one action path."""
    return "_".join(part.replace("-", "_").upper() for part in action.split("/")[1:])


# Both the public package-validation workflow and the repo-to-loop import workflow
# run the same test suite and therefore need the same system tools. Rendering this
# single setting into both keeps their environments aligned.
def _system_deps_step(packages: tuple[str, ...], *, guarded: bool) -> str:
    """Render the apt system-package install step for a validation workflow."""
    if not packages:
        return ""
    guard = "        if: steps.refs.outputs.import == 'true'\n" if guarded else ""
    # ``postgresql`` and ``libturbojpeg`` are requests, not apt names to pass
    # through: each is served below, never from the distro (see there).
    names = " ".join(
        package for package in packages if package not in {"postgresql", "libturbojpeg"}
    )
    lines = [
        # Cache the downloaded .debs, so a warm run never reaches the mirror
        # that stalled below. Keyed on the package list, so adding one busts it;
        # `apt-get install` is idempotent, so a hit merely skips the download.
        "      - name: Cache apt packages\n",
        guard,
        f"        uses: {GITHUB_ACTION_PINS['actions/cache'].uses}\n",
        "        with:\n",
        "          path: /var/cache/apt/archives\n",
        f"          key: apt-${{{{ runner.os }}}}-{_packages_key(packages)}\n",
        "      - name: Install system packages\n",
        guard,
        "        run: |\n",
        # Bounded and retried. An Ubuntu mirror stalled `apt-get update` for 44
        # minutes -- 02:23:21 to 03:07:36 -- until the 45-minute job cap
        # cancelled two exports, reporting only "The operation was canceled".
        # The command normally takes ~15s, and nothing here limited it.
        #
        # The timeout turns a hang into a fast, legible failure; the retry is
        # what still lets a transient stall succeed, since apt fell back from
        # the Azure mirror to archive.ubuntu.com within that same run. Failing
        # after three tries is a real outage and must stay red.
        "          for attempt in 1 2 3; do\n",
        "            timeout 120 sudo apt-get update && break\n",
        '            echo "apt-get update stalled (attempt $attempt)" >&2\n',
        "            sleep $((attempt * 10))\n",
        "          done\n",
        f"          timeout 300 sudo apt-get install -y --no-install-recommends {names}\n",
    ]
    if "postgresql" in packages:
        # ``postgresql`` in the list means "this package needs a real Postgres
        # WITH pgvector" (trackinizer's schema.sql runs `CREATE EXTENSION
        # vector`). The distro's apt packages are frozen per release and lag
        # what the schema needs (halfvec, pgvector >=0.7), so the server comes
        # from the PGDG repo instead, pinned to the same major every other box
        # runs. Inline rather than a shipped script: the public repo has no
        # ops/ tree, and `postgresql` itself is NOT installed from the distro
        # list above -- the metapackage would pull Ubuntu's older major beside
        # PGDG's. Without pgvector a runner that HAS Postgres (ubuntu-latest
        # preinstalls 16) fails every integration test with `extension
        # "vector" is not available` rather than skipping -- the capability
        # gate in the shared pre-commit config runs when `pg_config` is present.
        lines.append(
            "          sudo apt-get install -y --no-install-recommends "
            "postgresql-common ca-certificates curl gnupg\n",
        )
        lines.append(
            "          sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y\n",
        )
        lines.append("          timeout 120 sudo apt-get update\n")
        lines.append(
            "          timeout 300 sudo apt-get install -y --no-install-recommends "
            f"postgresql-{PG_MAJOR} postgresql-client-{PG_MAJOR} "
            f"postgresql-{PG_MAJOR}-pgvector\n",
        )
    if "libturbojpeg" in packages:
        # Pyturbojpeg 2.x needs libjpeg-turbo 3, which no apt release carries;
        # the package ships the installer every monorepo provisioner runs. The
        # import step finds the public tree under ``public-head``.
        lines.append(
            f"          bash {'public-head/' if guarded else ''}install-libjpeg-turbo.sh\n",
        )
    return "".join(lines)


# Hashed rather than joined: the names go into a cache key, which GitHub caps at 512
# characters, and a package list is unbounded.
def _packages_key(packages: tuple[str, ...]) -> str:
    """Return a cache-key segment identifying one apt package set."""
    return hashlib.sha256(" ".join(sorted(packages)).encode()).hexdigest()[:16]


# Every rendered file is prefixed with a DO-NOT-EDIT banner. Six of the seven export
# workflows were hand-edited for months precisely because nothing on the file said not
# to, so the banner is emitted here rather than written into each template, where the
# next new template would silently omit it.
def _render_template(
    name: str,
    values: dict[str, str],
    *,
    include_banner: bool = True,
) -> str:
    """Render one package-data template with explicit token replacement."""
    template = resources.files(f"{__package__}.templates").joinpath(name)
    # A test cannot change the process locale, so it cannot tell "UTF-8" or the
    # default encoding from "utf-8".
    text = template.read_text(encoding="utf-8")  # pragma: no mutate -- Locale is fixed.
    # Action pins are injected for every template rather than passed by each
    # caller: they are the same everywhere, and a caller that forgot one would
    # trip the unrendered-token check below instead of silently shipping a
    # stale version.
    for key, value in (_uses_placeholders() | values).items():
        text = text.replace(f"@@{key}@@", value)
    if "@@" in text:
        raise AssertionError(f"Unrendered token in template {name}.")
    return (_generated_banner(name) if include_banner else "") + text


def _generated_banner(template_name: str) -> str:
    """Return the DO-NOT-EDIT header for a file rendered from ``template_name``."""
    # Names carry a ``.tmpl`` suffix, so test the type BEFORE it: every
    # template rendered today is YAML or TOML, both ``#``-commented.
    comment = "#"
    # Public-safe wording: these files ship to the public repositories, whose
    # leak check rejects both monorepo paths and the generator's own name.
    return (
        f"{comment} DO NOT EDIT -- generated from {template_name} and this\n"
        f"{comment} package's sync config. Hand edits are overwritten; change\n"
        f"{comment} the template, the generator, or the sync config instead.\n"
    )


def _sync_auth(settings: SyncSettings, *, importing: bool) -> dict[str, str]:
    """Render credentials and identity checks for one direction of a sync pair."""
    if settings.sync_app_slug:
        credential_expression = "${{ steps.sync-app-token.outputs.token }}"
        app = {
            "AUTH_GUARD": (
                "        if: steps.settings.outputs.enabled == 'true'\n"
                if importing
                else ""
            ),
            "APP_OWNER": _yaml_str(
                (settings.source_repo if importing else settings.public_repo).split(
                    "/",
                    1,  # pragma: no mutate -- [0] is alike for any split limit.
                )[0],
            ),
            "APP_REPOSITORY": (
                "${{ env.TARGET_REPO }}"
                if importing
                else _yaml_str(settings.public_repo)
            ),
            "SYNC_APP_SLUG": _yaml_str(settings.sync_app_slug),
        }
        steps = _render_template(
            "sync-app-auth.yml.tmpl",
            app
            | {
                "APP_PERMISSIONS": "          permission-contents: write\n"
                "          permission-pull-requests: write\n"
                "          permission-workflows: write\n",
            },
            include_banner=False,  # pragma: no mutate -- None reads as False.
        )
        # The export's public CI job only reads runs: a write token there could
        # push to the public repository from a job that has no reason to.
        ci_steps = _render_template(
            "sync-app-auth.yml.tmpl",
            app | {"APP_PERMISSIONS": "          permission-actions: read\n"},
            include_banner=False,  # pragma: no mutate -- None reads as False.
        )
    else:
        credential_expression = (
            "${{ secrets.COPYBARISTA_IMPORT_TOKEN }}"
            if importing
            else "${{ secrets.COPYBARISTA_SYNC_TOKEN }}"
        )
        steps = (
            ""
            if importing
            else _render_template(
                "sync-personal-auth.yml.tmpl",
                {},
                include_banner=False,  # pragma: no mutate -- None reads as False.
            )
        )
        # A personal token carries its own scopes; the CI job checks it the same way.
        ci_steps = steps
    return {
        "SYNC_TOKEN": credential_expression,
        "SYNC_AUTH_STEPS": steps,
        "SYNC_CI_AUTH_STEPS": ci_steps,
        "EXPORT_JOB_TOKEN_ENV": (
            ""
            if settings.sync_app_slug
            else f"      GH_TOKEN: {credential_expression}\n"
        ),
        "EXPORT_STEP_TOKEN_ENV": (
            f"          GH_TOKEN: {credential_expression}\n"
            if settings.sync_app_slug
            else ""
        ),
        "SYNC_LOGIN_ENV": (
            ""
            if settings.sync_app_slug
            else "      COPYBARISTA_SYNC_TOKEN_LOGIN: "
            f"{_yaml_str(settings.sync_token_login)}\n"
        ),
        "IMPORT_CREDENTIAL_PROBE": (
            "${{ vars.SYNC_APP_ID != '' && secrets.SYNC_APP_PRIVATE_KEY != '' "
            "&& 'configured' || '' }}"
            if settings.sync_app_slug
            else credential_expression
        ),
        "IMPORT_CREDENTIAL_ERROR": (
            "Set SYNC_APP_ID and SYNC_APP_PRIVATE_KEY."
            if settings.sync_app_slug
            else "Set COPYBARISTA_IMPORT_TOKEN with repo and workflow scopes."
        ),
    }


def _validate_python_pin(public: Path) -> None:
    """Refuse a public tree whose checkout is not pinned to ``CHECKOUT_PYTHON_VERSION``."""
    pinned = (public / ".python-version").read_text(encoding="utf-8").strip()
    if pinned != CHECKOUT_PYTHON_VERSION:
        raise ConfigError(
            f".python-version must hold {CHECKOUT_PYTHON_VERSION}, not {pinned!r}.",
        )
    ignore = public / ".gitignore"
    lines = ignore.read_text(encoding="utf-8").splitlines() if ignore.exists() else []
    if any(line.strip() in {".python-version", "/.python-version"} for line in lines):
        raise ConfigError(".gitignore must not ignore .python-version.")


class _ReadKeys(Mapping[str, object]):
    """The ``[sync]`` table, recording each key the loader asks for.

    The accepted keys are then the ones read, so a setting the loader stops
    reading is rejected rather than kept in a list beside the loader.
    ``Mapping``'s ``get`` and ``in`` both look keys up through ``__getitem__``.
    """

    def __init__(self, table: dict[str, object]) -> None:
        self._table = table
        self.read: set[str] = set()

    @override
    def __getitem__(self, key: str, /) -> object:
        self.read.add(key)
        return self._table[key]

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._table)

    @override
    def __len__(self) -> int:
        return len(self._table)
