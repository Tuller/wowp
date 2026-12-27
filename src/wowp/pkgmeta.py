"""The .pkgmeta data model and parser."""

import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any

import yaml


class VcsType(Enum):
    GIT = "git"
    SVN = "svn"


# As a tag, this means the newest one instead of a tag with that name
LATEST_TAG = "latest"


@dataclass
class External:
    """Represents a single external dependency."""

    dest_path: str  # e.g., "Addon/libs/LibStub"
    url: str  # e.g., "https://repos.wowace.com/wow/libstub/tags/1.0"
    vcs_type: VcsType
    tag: str | None = None
    branch: str | None = None
    commit: str | None = None
    path: str | None = None  # Folder within the repository to use, if not all of it

    @property
    def is_pinned(self) -> bool:
        """Whether this always refers to the same content."""
        return bool(self.commit or (self.tag and self.tag != LATEST_TAG))


@dataclass
class PkgMeta:
    """Parsed .pkgmeta configuration."""

    package_as: str = ""
    move_folders: dict[str, str] = field(default_factory=dict)
    externals: list[External] = field(default_factory=list)
    ignore: list[str] = field(default_factory=list)


def _detect_vcs_type(url: str) -> VcsType:
    """Determine if URL is Git or SVN based on patterns."""
    if url.endswith(".git"):
        return VcsType.GIT
    if "github.com" in url or "gitlab.com" in url:
        return VcsType.GIT
    # Check for SVN markers: /trunk, /tags/, /branches/ (with or without trailing slash)
    if re.search(r"/(trunk|tags|branches)(/|$)", url):
        return VcsType.SVN
    return VcsType.GIT


def _parse_vcs_type(dest_path: str, url: str, type_name: Any = None) -> VcsType:
    """Return the explicit type if there is one, and otherwise guess from the URL."""
    if type_name is None:
        if not url.lower().endswith(".zip"):
            return _detect_vcs_type(url)
        type_name = "zip"
    try:
        return VcsType(type_name)
    except ValueError:
        raise ValueError(
            f"External '{dest_path}': type '{type_name}' is not supported. "
            f"Use 'git' or 'svn'."
        )


def _parse_path(dest_path: str, value: Any) -> str | None:
    """Normalize an external's 'path', which must stay inside the repository."""
    if value is None:
        return None
    path = PurePosixPath(str(value).strip())
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(
            f"External '{dest_path}': 'path' must be a folder inside the repository"
        )
    return str(path) if path.parts else None


def _parse_external(dest_path: str, value: Any) -> External:
    """Parse an external entry (simple string URL or expanded dict)."""
    if isinstance(value, str):
        return External(
            dest_path=dest_path, url=value, vcs_type=_parse_vcs_type(dest_path, value)
        )

    if not isinstance(value, dict):
        raise ValueError(f"External '{dest_path}': expected a URL or a mapping")

    # Expanded format with url, tag, branch, commit, type, path
    url = value.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError(
            f"External '{dest_path}': 'url' field is required and cannot be empty"
        )

    vcs_type = _parse_vcs_type(dest_path, url, value.get("type"))

    # Convert to strings, since YAML parses e.g. 1.0 as a float
    tag, branch, commit = (
        None if value.get(key) is None else str(value[key])
        for key in ("tag", "branch", "commit")
    )

    # Validate that only one version specifier is provided
    version_specifiers = [tag, branch, commit]
    if sum(1 for v in version_specifiers if v is not None) > 1:
        raise ValueError(
            f"External '{dest_path}': Cannot specify multiple of tag/branch/commit. "
            f"Only one version specifier should be provided."
        )

    return External(
        dest_path=dest_path,
        url=url,
        vcs_type=vcs_type,
        tag=tag,
        branch=branch,
        commit=commit,
        path=_parse_path(dest_path, value.get("path")),
    )


def parse_pkgmeta(pkgmeta_path: Path) -> PkgMeta:
    """Parse a .pkgmeta YAML file and return structured data."""
    data = yaml.safe_load(pkgmeta_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(".pkgmeta: expected 'key: value' settings")

    externals = data.get("externals") or {}
    if not isinstance(externals, dict):
        raise ValueError(".pkgmeta: 'externals' must map folders to URLs")

    move_folders = data.get("move-folders") or {}
    if not isinstance(move_folders, dict) or not all(
        isinstance(name, str) for pair in move_folders.items() for name in pair
    ):
        raise ValueError(".pkgmeta: 'move-folders' must map folders to folder names")

    ignore = data.get("ignore") or []
    if not isinstance(ignore, list) or not all(isinstance(p, str) for p in ignore):
        raise ValueError(".pkgmeta: 'ignore' must be a list of patterns")

    return PkgMeta(
        package_as=str(data.get("package-as") or ""),
        move_folders=move_folders,
        externals=[
            _parse_external(str(dest_path), value)
            for dest_path, value in externals.items()
        ],
        ignore=ignore,
    )


def load_pkgmeta(source_dir: Path) -> PkgMeta:
    """Parse source_dir/.pkgmeta, or return defaults if there is none."""
    pkgmeta_path = source_dir / ".pkgmeta"
    if pkgmeta_path.exists():
        return parse_pkgmeta(pkgmeta_path)
    return PkgMeta()
