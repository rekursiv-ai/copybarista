# Config Reference :coffee:

Copybarista configs are TOML files, preferably named `copy.barista.toml`. They
describe one single-commit workflow: select files below a source root, apply
transforms, and write the transformed tree to a folder or Git destination.

Copybarista can also translate a supported `copy.bara.sky` workflow into this
TOML format:

```bash
copybarista translate copy.bara.sky --workflow export --output copy.barista.toml
```

Direct `copy.bara.sky` input is accepted by `validate`, `export`, and
`publish-git`. Copybarista auto-translates the supported workflow internally,
validates it as Copybarista config, and then runs the normal engine.
Unsupported `copy.bara.sky` features fail with explicit config errors.

## Minimal Config

```toml
[workflow]
name = "example"
mode = "squash"
source_root = "path/in/source"

[destination.folder]
path = "/tmp/example-oss"

[files]
include = ["**"]
exclude = []
```

Run it with:

```bash
copybarista export copy.barista.toml /path/to/source
```

`/path/to/source` is the source checkout root. `workflow.source_root` is a
relative path inside that checkout.

## `[workflow]`

`name`:

Human-readable workflow name. Defaults to `default`.

`mode`:

Only `squash` is supported. Copybarista writes the current transformed tree
rather than preserving source history.

`source_root`:

Required relative path to export from the source checkout. Absolute paths and
paths containing `..` are rejected.

Copybarista exports the contents of this directory at the destination root.
Additional `[[files.copy]]` entries may assemble specific files or directories
from elsewhere in the same source checkout.

## `[files]`

`include`:

List of source-root-relative glob patterns to export. Defaults to `["**"]`.

`exclude`:

List of source-root-relative glob patterns to omit. Defaults to `[]`.

Copybarista supports `*`, `**`, `?`, brace alternation, character classes, and
escaped literal characters. It rejects absolute paths and `..` path traversal.
Brace alternation must contain at least two non-empty choices, such as
`{main,test}`. A pattern segment like `**/` requires at least one directory, so
use both `*.pyc` and `**/*.pyc` when root-level and nested files should match.

Common excludes:

```toml
exclude = [
  ".pytest_cache/**",
  "**/.pytest_cache/**",
  ".ruff_cache/**",
  "**/.ruff_cache/**",
  ".venv/**",
  "**/__pycache__/**",
  "*.pyc",
  "**/*.pyc",
  "*.egg-info/**",
  "**/*.egg-info/**",
  "build/**",
  "dist/**",
]
```

`[[files.moves]]`:

Ordered placement moves applied to selected `source_root` files, mirroring a
`copy.bara.sky` `core.move` sequence 1:1. Each entry relocates one
source-root-relative subtree to a public destination; moves apply top to bottom.

```toml
# Nest the whole package under `pkg/`...
[[files.moves]]
path = ""
destination = "pkg"

# ...then move repo metadata back out to the public root.
[[files.moves]]
path = "pkg/README.md"
destination = "README.md"

[[files.moves]]
path = "pkg/.github"
destination = ".github"
```

`path = ""` matches the whole selected tree; a non-empty `path` matches that
exact path or any path beneath it. `destination = ""` places the subtree at the
export root. Because moves apply in order, a whole-tree move followed by
per-subtree back-moves reproduces a blanket destination prefix with root-kept
exceptions. Import workflows reverse the same sequence, so a public path maps
back to exactly the source it came from. Directory moves like `pkg/.github`
cover the entire subtree.

`[[files.copy]]`:

Additional repo-relative files or directories to copy into the staged public
tree before transforms run. This is for packages that depend on selected shared
monorepo utilities but should not keep duplicate source files in the project
tree.

```toml
[[files.copy]]
source = "shared/json.py"
destination = "package/lib/json.py"

[[files.copy]]
source = "shared/web"
destination = "package/lib/web"
include = ["search.py", "useragents.txt", "__init__.py"]
exclude = []
```

`source` is relative to the source checkout root, not `workflow.source_root`.
`destination` is relative to the exported public tree. Directory copies preserve
paths below `source`; file copies write exactly to `destination`. Copybarista
fails if a copied destination collides with another exported file.

Import workflows map public changes under a copied destination back to the
configured `source`, so edits to `package/lib/json.py` can return to
`shared/json.py`.

`[[files.write]]`:

Generated files to materialize in the staged public tree before transforms run.
This is for tiny export-only files such as package `__init__.py` markers or
metadata snippets that do not belong as fake source files.

```toml
[[files.write]]
path = "package/lib/web/__init__.py"
content = "\"\"\"Web helper package.\"\"\"\n"
```

`path` is relative to the exported public tree. `content` is written as UTF-8.
Copybarista fails if a generated file collides with another exported file.
Import workflows treat generated paths as unmapped, so public edits to those
files must be handled by updating the export config.

`[[files.relocated]]`:

Import-only map for a public tree the export no longer ships because its source
moved elsewhere in the monorepo. A public edit under `public` imports to the
same path under `source`; a public deletion there imports as a no-op, so the
export retiring its old copy never deletes the new home. Entries match in
order, so list a narrower `public` first.

```toml
[[files.relocated]]
public = "typings"
source = "shared/typings/stubs"
```

## `[leak_check]`

Leak checks are read-only release gates over the transformed export tree. They
run after file selection, `[[files.copy]]`, `[[files.write]]`, and transforms,
but before folder or Git destinations are mutated. Use them to catch
source-only paths, unrewritten monorepo imports, private markers, internal
hostnames, or other strings that must never land in the public tree.

Copybarista reports the rule id, path, and line number. It does not print the
matched text, which keeps CI logs from echoing secrets.

`[[leak_check.forbidden_path]]`:

Reject matching exported paths:

```toml
[[leak_check.forbidden_path]]
id = "source-only-paths"
paths = ["private/**", "copy.barista.toml", ".github/workflows/pages.yml"]
message = "source-only path was exported"
```

`paths` uses the same supported glob syntax as `[files]`.

Every `files.exclude` pattern is also forbidden, so an excluded file is never
listed twice. The check maps each exported path back through `move` transforms
and `files.moves`, and reports `excluded-path` when the source-root path is
excluded. Paths that no move placed are `[[files.copy]]` destinations, outside
the exclude's source-root space; guard those with `forbidden_path`.

`[[leak_check.forbidden_text]]`:

Reject matching text in selected files:

```toml
[[leak_check.forbidden_text]]
id = "monorepo-imports"
pattern = "\\bloop\\."
paths = ["*.py", "**/*.py", "*.md", "**/*.md", "*.toml", "**/*.toml"]
exclude = ["tests/fixtures/**"]
message = "monorepo reference remained after export"
```

`pattern` is a Python regular expression compiled with multiline mode. `paths`
defaults to `["**"]`; `exclude` defaults to `[]`. `**/*.md` matches nested
Markdown files, so include `*.md` too when root-level files should be scanned.
Symlink contents are skipped, but symlink paths are still checked by
`forbidden_path` rules.

Run the same policy against an existing tree:

```bash
copybarista check-leaks copy.barista.toml /path/to/exported/tree
```

## `[[transform]]`

Transforms run after file selection and staging. Paths are relative to the
destination root, not the original monorepo root.

Each transform accepts:

`type`:

Required transform type. Supported values are `replace`, `ruff_format`,
`biome_format`, `strip_block`, `move`, `internal_lines`, and `uncomment`.

`path`:

Required destination-root-relative path. `replace`, `internal_lines`, and
`uncomment` accept a supported glob pattern. `ruff_format`, `biome_format`,
`strip_block`, and `move` require one exact file or directory path.

`id`:

Optional stable identifier for manifest output. If omitted, Copybarista derives
one from the transform position, type, and path.

`required`:

Boolean. Defaults to `true`. Required transforms fail when they do not change a
file.

### `replace`

Literal UTF-8 text replacement:

```toml
[[transform]]
type = "replace"
path = "tests/test_widget.py"
before = "from monorepo.packages.widget import"
after = "from widget import"
```

`before` and `after` are required strings, and `before` must be non-empty.
Replacement is literal and applied to the whole UTF-8 file; it is not regex
based. Unsupported transform options are rejected by config validation.

For change-request imports, Copybarista normally reverses a replacement by
swapping `after` back to `before`. If that automatic reversal would be unsafe,
set `reverse_before` and `reverse_after` together to define the public-to-source
replacement explicitly:

```toml
reverse_before = "from widget import"
reverse_after = "from monorepo.packages.widget import"
```

Renaming a vendored module takes two spellings in Python: the dotted token
(`import a.b.c`, `from a.b.c import x`, `lazy_import("a.b.c")`, `a.b.c.attr`)
and `from a.b import c`. A literal rule on the dotted token misses the second,
so set `module = true` and give both sides as dotted module paths; one rule
then covers every spelling, including `c` inside a comma list or a
parenthesised import block, and reverses the same way on import:

```toml
[[transform]]
type = "replace"
path = "**/*.py"
before = "monorepo.lib.userdirs"
after = "widget.lib.userdirs"
module = true
```

`module` excludes `regex_groups` and `reverse_before`/`reverse_after`. An
identifier that merely starts with the leaf (`userdirs_fixture`) or a module
that merely starts with the parent (`monorepo.libx`) is left alone.

A sibling package that ships under its own name takes a bare `after`
(`before = "monorepo.treekle"`, `after = "treekle"`). The bare name is also a
word, a distribution name and a command, so its reverse rewrites only what
resolves the package: an `import treekle` or `from treekle` statement, an
attribute or submodule access (`treekle.from_plain`), and the quoted target of
`lazy_import`, `import_module` or `find_spec`. `through_treekle_x`,
`version("treekle")` and "loaded via treekle." keep the bare name. Use a
literal rule for the same rename in non-Python files, such as a
`python -m treekle` line in YAML.

### `ruff_format`

Run Ruff fixes and formatting on the staged export tree:

```toml
[[transform]]
type = "ruff_format"
path = "."
```

Copybarista runs `ruff check --fix --no-cache <path>` and
`ruff format --no-cache <path>` after earlier transforms and before final
manifest hashing. Use it when import rewrites change Python import groups or
formatting. Public validation should then use read-only checks such as
`ruff check --no-fix --no-cache .` and
`ruff format --check --no-cache .`.

`ruff_format` is deterministic but not reversed during public change imports;
the final import verification re-exports the source tree and compares the
formatted result to the public head.

For this transform, `required = true` only requires the configured path to
exist. A no-op formatting pass succeeds.

### `biome_format`

Run Biome formatting on the staged export tree's TypeScript, JavaScript and CSS:

```toml
[[transform]]
type = "biome_format"
path = "."
```

Copybarista runs `npx --yes @biomejs/biome@<version> format --write <path>` in
the staged root, where `<version>` comes from the `$schema` URL of the staged
`biome.json`; ship that file with a `[[files.copy]]`. Use it when rewrites change
line lengths in web sources that a public `biome-check` hook checks. Like
`ruff_format`, it is not reversed on import; an imported file under its path is
re-formatted with the source tree's own `biome.json`.

### `move`

Relocate a staged file or directory after file selection and `[[files.copy]]`
assembly:

```toml
[[transform]]
type = "move"
path = "_stubs/ty_extensions"
destination = "ty_extensions"
```

`destination` is required and must be a relative destination-root path.
Copybarista records manifest entries at the moved destination, so manifests and
Git exports describe the actual public tree. Use this for small public layout
adjustments; use `source_root` and `[[files.copy]]` for primary selection and
multi-source assembly.

### `strip_block`

Remove a marked text block:

```toml
[[transform]]
type = "strip_block"
path = "README.md"
start = "<!-- copybarista:strip:start -->"
end = "<!-- copybarista:strip:end -->"
inclusive = true
```

`start` and `end` are required strings. `inclusive` defaults to `true`, which
removes both marker lines and the text between them.
`path` must be one exact file path because removed block contents cannot be
mapped back safely during public change imports.

Markers are exact config strings. Copybarista does not hardcode marker names or
automatically alias marker families. To strip `copybarista:*` markers, configure
those exact strings; to strip `copybara:*` markers, configure those exact
strings. If a file may contain either marker family, add two `strip_block`
transforms and set `required = false` when one family may be absent.

## `[destination.folder]`

`path`:

Default folder destination for `copybarista export`. The CLI `--folder-dir`
flag overrides this value.

Folder export replaces the destination contents after safety checks. Existing
destinations require `--force`.

## `[destination.git]`

```toml
[destination.git]
url = "file:///tmp/example-oss.git"
branch = "main"
committer_name = "Example Export"
committer_email = "opensource@example.com"
```

`url`:

Required for `copybarista publish-git`. Local paths and `file://` URLs are
supported. Local remotes must already be Git repositories or existing empty
directories that Copybarista can initialize as bare repositories.

`branch`:

Destination branch. Defaults to `main`.

`committer_name` and `committer_email`:

Optional Git identity for the generated commit. If omitted, Git must already
provide `user.name` and `user.email` through repository, global, or system
config.

Git export creates one commit only when the transformed tree differs from the
destination branch, then pushes `HEAD` to the configured branch. It updates a
cached bare mirror before creating the temporary checkout. Like folder export,
Git export replaces all non-`.git` worktree contents for the supported single-commit
workflow.

## CLI Reference

Validate a config:

```bash
copybarista validate CONFIG [--workflow NAME]
```

Translate supported `copy.bara.sky` syntax to Copybarista TOML:

```bash
copybarista translate COPY_BARA_SKY [--workflow NAME] [--output CONFIG]
```

For a typical file named `copy.bara.sky`:

```bash
copybarista translate copy.bara.sky --workflow export \
  --output copy.barista.toml
```

Export to a folder:

```bash
copybarista export CONFIG SOURCE_REF [--workflow NAME] \
  [--folder-dir DIR] [--force] [--json]
```

Export to Git:

```bash
copybarista publish-git CONFIG SOURCE_REF [--workflow NAME] [--json]
```

Import a public change request into a source-of-truth checkout:

```bash
copybarista import-change CONFIG \
  --public-base DIR \
  --public-head DIR \
  --source-base DIR \
  --destination DIR \
  [--workflow NAME] \
  [--no-verify] \
  [--json]
```

Write reusable package sync scaffolding:

```bash
copybarista init-sync ROOT \
  --package-name NAME \
  --source-root PATH \
  --public-repo OWNER/REPO \
  --source-repo OWNER/REPO \
  --copybarista-project-path PATH \
  [--sync-label LABEL] \
  [--release-check-script PATH] \
  [--forbidden-pr-text TEXT] \
  [--validation-python-version VERSION] \
  [--sync-user-name NAME] \
  [--sync-user-email EMAIL] \
  [--overwrite]
```

Validate generated package sync scaffolding:

```bash
copybarista check-sync-config ROOT
```

Render the source-repository export workflow from package sync metadata:

```bash
copybarista write-export-workflow copybarista.sync.toml [--output PATH] \
  [--source-ref ROOT]
```

The workflow triggers on the source root, every `export_watch_paths` entry, and
each file the export reads outside the source root: every `[[files.copy]]`
source, every file the `[files.pyproject]` render reads, and the root `uv.lock`
when `refresh_public_lockfile` is set. `--source-ref` (default `.`) is the
source checkout root those paths are relative to.

## `[files.pyproject]`

Renders the export's root `pyproject.toml` instead of copying one:

```toml
[files.pyproject]
project = "packages/widget/pyproject.toml"
base = "pyproject.toml"

[files.pyproject.replace]
"@@PKG@@" = "widget"
```

`base` holds what every package shares; `project`, the package's own file, is merged
over it key by key. `replace`, optional, names text to replace in the base first. In
either file, `# copybarista:internal` lines and blocks never ship, and
`# copybarista:external` ones ship uncommented. The project file itself never ships,
and no public file but the root `pyproject.toml` imports onto it. The
`copybarista.pyproject` docstring is the format's reference.

## `copybarista.sync.toml`

`init-sync` writes package sync metadata to `copybarista.sync.toml`. The
`[sync]` table identifies the package, public repository, source repository,
branch prefixes, validation commands, and sync identity used by generated
GitHub workflows. Set `release_check_script` to a project-relative checker when
the source export workflow should validate the exported release tree before
opening or updating the public PR. Set `refresh_public_lockfile = true` when the
source lockfile is private or source-specific but the public export should
publish a generated `uv.lock`; the export workflow runs `uv lock` in the public
checkout before validation, and the import workflow ignores that generated
`uv.lock` when mapping source-owned public changes back to the private checkout.

The optional `[pull_request]` table controls source-to-public export PR text:

```toml
[pull_request]
default_title = "Update Configgle export"
default_body = "Updates the generated Configgle public repository export."
require_pr_metadata = false
metadata_source = "commit_messages"
replay_bootstrap_base = ""
publish_source_rev = false
```

`default_title` and `default_body` are used when no commit metadata supplies PR
text. Ordinary commit subjects and bodies are ignored for generated PR text;
only `Copybarista-PR-Title` and `Copybarista-PR-Body` opt strings into public
PR rendering. `require_pr_metadata` makes the export fail if the replay range
contains no `Copybarista-PR-*` fields. `metadata_source` is currently only
`commit_messages`. `replay_bootstrap_base` is a source revision used for
one-time migration when an existing generated PR has no replay marker. Existing
generated branches with no open PR migrate from the current source commit's
parent and write markers on the next export. `publish_source_rev` opts into raw
source revision markers; leave it false when the public repository should see
only source-revision digests.

Source commit messages can drive the generated export PR:

```text
Copybarista-PR-Scope: configgle
Copybarista-PR-Title: Public PR title
Copybarista-PR-Body-Mode: append
Copybarista-PR-Body:
Public reviewer context.
```

Title uses latest-value-wins semantics. Body mode defaults to `append`;
`replace` rewrites the managed PR description. Missing fields preserve the
previous managed state. Source attribution is represented in generated git
commit author and `Co-authored-by` metadata, not in the PR description.
`Copybarista-PR-Author` is not supported because attribution comes from git
author metadata.
Copybarista replays relevant commits on every export run, so failed runs can be
retried without losing PR text.

When the target public repository has `.github/PULL_REQUEST_TEMPLATE.md`,
Copybarista fills the template's `## Summary` section with the managed PR text
and marks validation/testing checklist items as complete after validation
passes. Human `## Checklist` sections are omitted from automated export PRs.
Repositories without a PR template use Copybarista's built-in body layout.

`Copybarista-PR-Scope` is optional. Use it when one source commit contains
different public PR text for multiple generated repositories. Each package
workflow uses unscoped metadata plus blocks whose scope matches its package
name; another `Copybarista-PR-Scope:` line starts the next block.

`--json` prints the export manifest to stdout. Without `--json`, successful
commands are quiet.

`CONFIG` can be a native Copybarista TOML file or a supported `copy.bara.sky`
file. The `copy.bara.sky` import path supports the documented subset only;
arbitrary Starlark, unsupported workflow modes, review workflows, remote
origins, unsupported glob constructs, and unsupported transform options are
rejected.
`--workflow` selects a named workflow from `copy.bara.sky`; `publish-git`
defaults to `export_git`, and other commands default to `export`.

`--force` is required when a folder export destination already exists.
Destination replacement still follows Copybarista's safety checks.

`import-change` expects local checkouts. It computes the public diff between
`--public-base` and `--public-head`, maps changed paths back under
`workflow.source_root`, reverses supported literal replacements, writes the
mapped changes into `--destination`, and re-exports that destination to confirm
it reproduces `--public-head`. It ignores VCS and `.copybarista` metadata while
diffing, refuses writes that target metadata paths, and rejects excluded paths,
non-reversible transforms such as `strip_block`, escaping symlinks, and public
base mismatches. If any step fails, touched destination paths are restored.

`--no-verify` skips the public-base and final re-export checks and prints a
warning to stderr. It is intended only for local diagnosis because it removes
the main protection against stale bases and incomplete reverse mappings.

## Manifest

The JSON manifest has this shape:

```json
{
  "files": [
    {
      "destination": "README.md",
      "sha256": "...",
      "size": 128,
      "source": "packages/widget/README.md"
    }
  ],
  "transforms": [
    {
      "changed": 1,
      "count": 1,
      "files": [
        {
          "count": 1,
          "destination": "README.md",
          "source": "packages/widget/README.md"
        }
      ],
      "id": "1:strip_block:README.md",
      "path": "README.md",
      "type": "strip_block"
    }
  ]
}
```

File order and JSON keys are deterministic.
For symlinks, `size` and `sha256` describe the link target text rather than the
target file contents.
