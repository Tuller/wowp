"""Which WoW client directories to deploy to."""

import os
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

import yaml

USER_TARGETS_FILE = (
    Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    / "wowp"
    / "targets.yaml"
)
BUNDLED_TARGETS_FILE = resources.files("wowp") / "targets.yaml"

# flavor -> channel -> list of client directory names (e.g. "retail" -> _retail_)
TargetMap = dict[str, dict[str, list[str]]]


def load_target_map(path: Path | Traversable | None = None) -> TargetMap:
    """Load the target map from path, else the user config, else bundled defaults."""
    if path is None:
        path = USER_TARGETS_FILE if USER_TARGETS_FILE.exists() else BUNDLED_TARGETS_FILE

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not all(
        isinstance(channels, dict)
        and all(isinstance(targets, list) for targets in channels.values())
        for channels in data.values()
    ):
        raise ValueError(
            f"Invalid targets config {path}: expected flavor -> channel -> list"
        )
    return data


def get_target_dirs(
    wow_home: Path,
    flavors: list[str],
    channels: list[str],
    target_map: TargetMap,
) -> list[Path]:
    """Get target directories based on flavors and channels."""
    targets = set()

    for flavor in flavors:
        for channel in channels:
            targets.update(target_map.get(flavor, {}).get(channel, []))

    return [
        target_dir
        for target in targets
        if (target_dir := wow_home / f"_{target}_" / "Interface" / "AddOns").exists()
    ]
