"""Which WoW client directories to deploy to."""

import os
import tomllib
from importlib import resources
from pathlib import Path
from typing import Any

USER_CONFIG_FILE = (
    Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    / "wowp"
    / "config.toml"
)
BUNDLED_TARGETS_FILE = resources.files("wowp") / "targets.toml"

# flavor -> channel -> list of client directory names (e.g. "retail" -> _retail_)
TargetMap = dict[str, dict[str, list[str]]]


def load_target_map(config_path: Path = USER_CONFIG_FILE) -> TargetMap:
    """Load the bundled targets, with any channels set in the user config replaced."""
    targets: TargetMap = tomllib.loads(BUNDLED_TARGETS_FILE.read_text(encoding="utf-8"))

    for flavor, channels in _load_user_targets(config_path).items():
        targets[flavor] = targets.get(flavor, {}) | channels
    return targets


def _load_user_targets(config_path: Path) -> TargetMap:
    """Read and validate the [targets] table of the user config, if there is one."""
    if not config_path.exists():
        # Before config.toml, overrides lived in targets.yaml
        legacy_path = config_path.with_name("targets.yaml")
        if legacy_path.exists():
            raise ValueError(
                f"{legacy_path} is no longer supported. Move your changes to "
                f"{config_path}, under [targets.<flavor>], then delete it."
            )
        return {}

    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise ValueError(f"{config_path}: {e}") from e

    unknown = config.keys() - {"targets"}
    if unknown:
        raise ValueError(
            f"{config_path}: unknown setting: {', '.join(sorted(unknown))} "
            f"(targets go under [targets.<flavor>])"
        )

    targets = config.get("targets", {})
    if not _is_target_map(targets):
        raise ValueError(
            f"{config_path}: each [targets.<flavor>] channel must be a list of names, "
            f'e.g. live = ["retail"]'
        )
    return targets


def _is_target_map(value: Any) -> bool:
    return isinstance(value, dict) and all(
        isinstance(channels, dict)
        and all(
            isinstance(names, list) and all(isinstance(name, str) for name in names)
            for names in channels.values()
        )
        for channels in value.values()
    )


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
