"""The .pkgmeta data model and parser."""

import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path, PurePosixPath, PureWindowsPath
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


# Git URLs that can be followed by a folder within the repository
_GIT_URL_WITH_FOLDER = re.compile(
    r"(?P<repo>.+?\.git"
    r"|https://github\.com/[^/]+/[^/]+"
    r"|https://repos\.(?:curseforge|wowace)\.com/wow/[^/]+)"
    r"/(?P<folder>.+)"
)


def _split_git_url(url: str) -> tuple[str, str]:
    """Split a Git URL into the repository and the folder after it, if any."""
    match = _GIT_URL_WITH_FOLDER.fullmatch(url)
    if not match or url.endswith(".git"):
        return url, ""
    return match["repo"], match["folder"]


def _detect_vcs_type(url: str) -> VcsType:
    """Determine if URL is Git or SVN based on patterns."""
    if re.search(r"\.git(/|$)", url):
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


def _is_outside(path: str) -> bool:
    """Whether a path is absolute or has "..", with either kind of slash."""
    windows_path = PureWindowsPath(path)  # Takes both kinds
    return bool(windows_path.anchor) or ".." in windows_path.parts


def _check_package_path(setting: str, path: str) -> str:
    """
    Require a path to be a folder inside the package.

    Folders at these paths get replaced, so they must not lead anywhere else.
    """
    if _is_outside(path) or not PurePosixPath(path).parts:
        raise ValueError(
            f".pkgmeta: '{path}' in '{setting}' must be a folder inside the package"
        )
    return path


def _parse_path(dest_path: str, value: Any) -> str | None:
    """Normalize an external's 'path', which must stay inside the repository."""
    if value is None:
        return None
    path = PurePosixPath(str(value).strip())
    if _is_outside(str(path)):
        raise ValueError(
            f"External '{dest_path}': 'path' must be a folder inside the repository"
        )
    return str(path) if path.parts else None


def _parse_external(dest_path: str, value: Any) -> External:
    """Parse an external entry (simple string URL or expanded dict)."""
    if isinstance(value, str):
        value = {"url": value}

    if not isinstance(value, dict):
        raise ValueError(f"External '{dest_path}': expected a URL or a mapping")

    # Expanded format with url, tag, branch, commit, type, path
    url = value.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError(
            f"External '{dest_path}': 'url' field is required and cannot be empty"
        )

    vcs_type = _parse_vcs_type(dest_path, url, value.get("type"))

    path = _parse_path(dest_path, value.get("path"))
    if vcs_type == VcsType.GIT:
        url, folder = _split_git_url(url)
        if folder:
            path = _parse_path(dest_path, f"{folder}/{path or ''}")

    # Convert to strings, since YAML parses e.g. 1.0 as a float
    refs = {
        key: None if value.get(key) is None else str(value[key])
        for key in ("tag", "branch", "commit")
    }

    # Git and SVN would take these for options
    for key, setting in {"url": url, **refs}.items():
        if setting and setting.startswith("-"):
            raise ValueError(f"External '{dest_path}': '{key}' cannot start with '-'")

    # Validate that only one version specifier is provided
    if sum(ref is not None for ref in refs.values()) > 1:
        raise ValueError(
            f"External '{dest_path}': Cannot specify multiple of tag/branch/commit. "
            f"Only one version specifier should be provided."
        )

    return External(
        dest_path=dest_path,
        url=url,
        vcs_type=vcs_type,
        path=path,
        **refs,
    )


def _read_yaml(pkgmeta_path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(pkgmeta_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise ValueError(f".pkgmeta: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(".pkgmeta: expected 'key: value' settings")
    return data


def _parse_ignore(data: dict[str, Any]) -> list[str]:
    ignore = data.get("ignore") or []
    if not isinstance(ignore, list) or not all(isinstance(p, str) for p in ignore):
        raise ValueError(".pkgmeta: 'ignore' must be a list of patterns")
    return ignore


def parse_ignore_list(pkgmeta_path: Path) -> list[str]:
    """Parse only the ignore list, whether or not the rest is supported."""
    return _parse_ignore(_read_yaml(pkgmeta_path))


def parse_pkgmeta(pkgmeta_path: Path) -> PkgMeta:
    """Parse a .pkgmeta YAML file and return structured data."""
    data = _read_yaml(pkgmeta_path)

    externals = data.get("externals") or {}
    if not isinstance(externals, dict):
        raise ValueError(".pkgmeta: 'externals' must map folders to URLs")

    move_folders = data.get("move-folders") or {}
    if not isinstance(move_folders, dict) or not all(
        isinstance(name, str) for pair in move_folders.items() for name in pair
    ):
        raise ValueError(".pkgmeta: 'move-folders' must map folders to folder names")
    for name in (*move_folders, *move_folders.values()):
        _check_package_path("move-folders", name)

    package_as = str(data.get("package-as") or "")
    if package_as in (".", "..") or re.search(r"[\\/:]", package_as):
        raise ValueError(".pkgmeta: 'package-as' must be a folder name, not a path")

    return PkgMeta(
        package_as=package_as,
        move_folders=move_folders,
        externals=[
            _parse_external(_check_package_path("externals", str(dest_path)), value)
            for dest_path, value in externals.items()
        ],
        ignore=_parse_ignore(data),
    )


def load_pkgmeta(source_dir: Path) -> PkgMeta:
    """Parse source_dir/.pkgmeta, or return defaults if there is none."""
    pkgmeta_path = source_dir / ".pkgmeta"
    if pkgmeta_path.exists():
        return parse_pkgmeta(pkgmeta_path)
    return PkgMeta()
