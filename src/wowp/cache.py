"""On-disk cache of fetched externals."""

import hashlib
import json
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from wowp.pkgmeta import External

EXTERNALS_CACHE_DIR = Path.home() / ".cache" / "wowp" / "externals"
CACHE_MAX_AGE_HOURS = 24
META_FILENAME = ".wowp_meta.json"

# Increase when externals are cached differently, to replace existing entries
CACHE_FORMAT = 2


class ExternalsCache:
    """Manages cached external dependencies."""

    def __init__(self, cache_dir: Path = EXTERNALS_CACHE_DIR):
        self.cache_dir = cache_dir

    def get_cache_key(self, external: External) -> str:
        """Generate unique cache key for an external."""
        url_hash = hashlib.sha256(external.url.encode()).hexdigest()[:12]
        dest_name = Path(external.dest_path).name

        # Include version specifier in cache key to prevent collisions
        # when same URL is used with different tags/branches/commits
        version_spec = ""
        if external.tag:
            version_spec = f"_tag-{external.tag}"
        elif external.branch:
            version_spec = f"_branch-{external.branch}"
        elif external.commit:
            version_spec = f"_commit-{external.commit}"

        # Hashed, since it can contain slashes
        path_spec = ""
        if external.path:
            path_hash = hashlib.sha256(external.path.encode()).hexdigest()[:12]
            path_spec = f"_path-{path_hash}"

        return f"{url_hash}_{dest_name}{version_spec}{path_spec}"

    def get_cache_path(self, external: External) -> Path:
        """Return cache path for an external."""
        return self.cache_dir / self.get_cache_key(external)

    def get_meta_path(self, external: External) -> Path:
        """Return metadata file path for an external."""
        return self.get_cache_path(external) / META_FILENAME

    def is_cached(self, external: External) -> bool:
        """Check if external exists in cache."""
        try:
            meta = json.loads(self.get_meta_path(external).read_text())
        except (OSError, json.JSONDecodeError):
            return False
        return meta.get("format") == CACHE_FORMAT

    def is_stale(self, external: External) -> bool:
        """Check if cached external is stale and needs refresh."""
        if not self.is_cached(external):
            return True

        # Tagged or commit-pinned externals never go stale
        if external.is_pinned:
            return False

        # Check age for trunk/branch/latest tag externals
        try:
            meta = json.loads(self.get_meta_path(external).read_text())
            age_hours = (time.time() - meta.get("fetched_at", 0)) / 3600
            return age_hours > CACHE_MAX_AGE_HOURS
        except (OSError, json.JSONDecodeError):
            return True

    def get(self, external: External) -> Path | None:
        """Get path to cached external if valid, else None."""
        if self.is_cached(external) and not self.is_stale(external):
            return self.get_cache_path(external)
        return None

    def put(
        self,
        external: External,
        source_path: Path,
        ignore: Callable[[str, list[str]], set[str]] | None = None,
    ) -> Path:
        """
        Copy fetched external to cache, return cache path.

        ignore is passed to shutil.copytree, to leave out files.
        """
        cache_path = self.get_cache_path(external)

        # Remove old cache if exists
        if cache_path.exists():
            shutil.rmtree(cache_path)

        # Copy to cache
        shutil.copytree(source_path, cache_path, ignore=ignore)

        # Write metadata
        meta = {
            "format": CACHE_FORMAT,
            "url": external.url,
            "fetched_at": time.time(),
            "tag": external.tag,
            "branch": external.branch,
            "commit": external.commit,
            "path": external.path,
            "vcs_type": external.vcs_type.value,
        }
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.get_meta_path(external).write_text(json.dumps(meta, indent=2))

        return cache_path

    def clear_all(self) -> None:
        """Clear entire cache."""
        if self.cache_dir.exists():
            shutil.rmtree(self.cache_dir)

    def get_cache_info(self) -> dict[str, Any]:
        """Return cache statistics."""
        if not self.cache_dir.exists():
            return {"total_size": 0, "entry_count": 0, "entries": []}

        entries = []
        total_size = 0

        for entry_dir in self.cache_dir.iterdir():
            if not entry_dir.is_dir():
                continue

            meta_path = entry_dir / META_FILENAME
            entry_size = sum(
                f.stat().st_size for f in entry_dir.rglob("*") if f.is_file()
            )
            total_size += entry_size

            entry_info = {"name": entry_dir.name, "size": entry_size}
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text())
                    entry_info["url"] = meta.get("url", "unknown")
                    entry_info["fetched_at"] = meta.get("fetched_at", 0)
                except (OSError, json.JSONDecodeError):
                    pass

            entries.append(entry_info)

        return {
            "total_size": total_size,
            "entry_count": len(entries),
            "entries": entries,
        }
