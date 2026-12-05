"""Single source of truth for third-party GitHub Action pins."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True, slots=True, kw_only=True)
class ActionPin:
    """One action's immutable revision, plus the version humans read."""

    action: str

    sha: str

    version: str

    @property
    def major(self) -> int:
        """Return the semantic-version major from the readable version."""
        return int(self.version.removeprefix("v").split(".", 1)[0])

    @property
    def ref(self) -> str:
        """What parsed YAML holds; comments are not part of the value."""
        return f"{self.action}@{self.sha}"

    @property
    def uses(self) -> str:
        """What workflow source says: immutable ref plus readable version."""
        return f"{self.ref} # {self.version}"


GITHUB_ACTION_PINS: Final = {
    pin.action: pin
    for pin in (
        ActionPin(
            action="actions/cache",
            sha="55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
            version="v6.1.0",
        ),
        ActionPin(
            action="actions/cache/restore",
            sha="55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
            version="v6.1.0",
        ),
        ActionPin(
            action="actions/cache/save",
            sha="55cc8345863c7cc4c66a329aec7e433d2d1c52a9",
            version="v6.1.0",
        ),
        ActionPin(
            action="actions/checkout",
            sha="3d3c42e5aac5ba805825da76410c181273ba90b1",
            version="v7.0.1",
        ),
        ActionPin(
            action="actions/configure-pages",
            sha="45bfe0192ca1faeb007ade9deae92b16b8254a0d",
            version="v6",
        ),
        ActionPin(
            action="actions/create-github-app-token",
            sha="64ab729a6294000f5aa4a4bc0b73d1f32bc45510",
            version="v3.3.0",
        ),
        ActionPin(
            action="actions/deploy-pages",
            sha="cd2ce8fcbc39b97be8ca5fce6e763baed58fa128",
            version="v5",
        ),
        ActionPin(
            action="actions/download-artifact",
            sha="9000827ccba6bdab643e8b6fd33ac0654aef8333",
            version="v8.0.2",
        ),
        ActionPin(
            action="actions/setup-node",
            sha="820762786026740c76f36085b0efc47a31fe5020",
            version="v7.0.0",
        ),
        ActionPin(
            action="actions/setup-python",
            sha="6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
            version="v7.1.0",
        ),
        ActionPin(
            action="actions/upload-artifact",
            sha="cf430e030ddbb5b0abf93d22962f4752f3646cd9",
            version="v7",
        ),
        ActionPin(
            action="actions/upload-pages-artifact",
            sha="fc324d3547104276b827a68afc52ff2a11cc49c9",
            version="v5",
        ),
        ActionPin(
            action="astral-sh/setup-uv",
            sha="68559e99cc807c1eb7e9238fd43a15bba460eec2",
            version="v10.3.3",
        ),
        ActionPin(
            action="docker/build-push-action",
            sha="c3c9e263c25d99ce0380d002d59b67737d91b0dc",
            version="v7",
        ),
        ActionPin(
            action="docker/login-action",
            sha="81c6f93d4bc991e510b342a00b419b3bb4efc5c6",
            version="v4",
        ),
        ActionPin(
            action="docker/metadata-action",
            sha="dc802804100637a589fabce1cb79ff13a1411302",
            version="v6.2.0",
        ),
        ActionPin(
            action="docker/setup-buildx-action",
            sha="f87e5991a6d7451dcb8d9637bfbc97413f497069",
            version="v4",
        ),
        ActionPin(
            action="docker/setup-qemu-action",
            sha="99012661954931238ded8c8b007157a8430204e1",
            version="v4.4.0",
        ),
        ActionPin(
            action="PyO3/maturin-action",
            sha="e83996d129638aa358a18fbd1dfb82f0b0fb5d3b",
            version="v1.51.0",
        ),
        ActionPin(
            action="pypa/gh-action-pypi-publish",
            sha="dc37677b2e1c63e2034f94d8a5b11f265b73ba33",
            version="v1.14.2",
        ),
        ActionPin(
            action="ruby/setup-ruby",
            sha="95ef2b042f9d7a56d8268cba8559e2842e2ad01b",
            version="v1",
        ),
    )
}
"""Every third-party GitHub Action revision this repository permits.

Pinned to full commit SHAs, not tags: tags are mutable. The trailing version in
``ActionPin.uses`` is load-bearing because workflow review needs a readable
release line while the runner consumes the immutable commit.
"""


def action_ref(action: str) -> str:
    """Return the pinned ``owner/name@sha`` reference for one action.

    Args:
      action: Action.

    Returns:
      result: The str.

    """
    return GITHUB_ACTION_PINS[action].ref
