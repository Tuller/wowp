"""Assembling an addon package from source and externals."""

import os
import shutil
import subprocess
from pathlib import Path

from wowp.cache import ExternalsCache
from wowp.console import (
    Color,
    checkmark,
    colorize,
    error,
    print_warning,
    status,
)
from wowp.fetcher import ExternalFetcher
from wowp.ignore import build_ignore_matcher
from wowp.pkgmeta import PkgMeta, load_pkgmeta
from wowp.toc import has_matching_toc, infer_package_name


def get_project_version(project_dir: Path) -> str:
    """Get version string from git tags/commits."""
    try:
        result = subprocess.run(
            ["git", "describe", "--tags", "--always", "--abbrev=7"],
            cwd=project_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except subprocess.CalledProcessError:
        return "dev"


class AddonBuilder:
    """Builds addon package from source."""

    def __init__(self, source_dir: Path, output_dir: Path, force_refresh: bool = False):
        self.source_dir = source_dir
        self.output_dir = output_dir
        self.force_refresh = force_refresh
        self.cache = ExternalsCache()

    def build(self) -> list[Path]:
        """Build addon and return list of output directories."""
        pkgmeta = load_pkgmeta(self.source_dir)
        package_name = pkgmeta.package_as or self._default_package_name(pkgmeta)
        version = get_project_version(self.source_dir)
        status("Building", f"{package_name} {colorize(version, Color.CYAN)}")

        # When we have move-folders, the source files go into a package subdirectory
        # and move-folders paths are relative to the staging root
        staging_dir = self.output_dir
        package_dir = staging_dir / package_name
        package_dir.mkdir(parents=True, exist_ok=True)

        # Fetch externals to the package directory
        if pkgmeta.externals:
            self._fetch_externals(pkgmeta, package_dir)

        # Copy, move, and replace keywords
        self._copy_addon_files(pkgmeta, package_dir)
        addon_dirs = self._apply_move_folders(pkgmeta, staging_dir, package_name)
        self._replace_keywords(addon_dirs, version)

        for addon_dir in addon_dirs:
            if not has_matching_toc(addon_dir):
                print_warning(
                    f"{addon_dir.name} won't load in game: "
                    f"it has no {addon_dir.name}.toc"
                )

        return addon_dirs

    def _default_package_name(self, pkgmeta: PkgMeta) -> str:
        """Name the package after its TOC files, leaving out ignored ones."""
        matcher = build_ignore_matcher(self.source_dir, pkgmeta)
        tocs = [
            toc for toc in self.source_dir.glob("*.toc") if not matcher.is_ignored(toc)
        ]
        return infer_package_name(tocs, self.source_dir)

    def _fetch_externals(self, pkgmeta: PkgMeta, staging_dir: Path) -> None:
        """Fetch all external dependencies."""
        status("Fetching", f"{len(pkgmeta.externals)} externals", flush=True)

        fetcher = ExternalFetcher(self.cache, pkgmeta.ignore)
        for batch in fetcher.group_externals(pkgmeta.externals):
            names = ", ".join(Path(e.dest_path).name for e in batch[:3])
            if len(batch) > 3:
                names += f", ... ({len(batch)} total)"
            print(f"{'':>13}{names}", end=" ", flush=True)

            try:
                fetcher.fetch_batch(batch, staging_dir, self.force_refresh)
                print(checkmark())
            except Exception as e:
                print(error("✗"))
                raise RuntimeError(f"Failed to fetch {names}: {e}")

    def _copy_addon_files(self, pkgmeta: PkgMeta, staging_dir: Path) -> None:
        """Copy addon source files, respecting ignore patterns."""

        ignore_matcher = build_ignore_matcher(self.source_dir, pkgmeta)

        # Walk source directory, pruning ignored directories, and copy files
        for dirpath, dirnames, filenames in os.walk(self.source_dir):
            current = Path(dirpath)
            dirnames[:] = [
                d
                for d in dirnames
                if not ignore_matcher.is_ignored(current / d, is_dir=True)
            ]

            for filename in filenames:
                src_path = current / filename
                if ignore_matcher.is_ignored(src_path):
                    continue

                dest_path = staging_dir / src_path.relative_to(self.source_dir)

                # Skip if file already exists (e.g., from externals)
                if dest_path.exists():
                    continue

                dest_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_path, dest_path)

    def _apply_move_folders(
        self, pkgmeta: PkgMeta, staging_dir: Path, package_name: str
    ) -> list[Path]:
        """Apply move-folders mappings and return final addon directories."""
        package_dir = staging_dir / package_name

        if not pkgmeta.move_folders:
            # No move-folders, package_dir is the only addon
            return [package_dir]

        # First pass: move all sources to temp locations to avoid conflicts
        temp_moves: list[tuple] = []  # (temp_path, dest_path)
        addon_dirs = []

        for src_rel, dest_name in pkgmeta.move_folders.items():
            src_path = staging_dir / src_rel
            dest_path = self.output_dir / dest_name

            if not src_path.exists():
                continue

            # Move to temp location first
            temp_path = staging_dir / f".temp_{dest_name}"
            if temp_path.exists():
                shutil.rmtree(temp_path)
            shutil.move(str(src_path), str(temp_path))
            temp_moves.append((temp_path, dest_path))

        # Second pass: move from temp to final destinations
        for temp_path, dest_path in temp_moves:
            if dest_path.exists():
                shutil.rmtree(dest_path)
            shutil.move(str(temp_path), str(dest_path))
            addon_dirs.append(dest_path)

        # Clean up empty directories in the package dir
        self._cleanup_empty_dirs(package_dir)

        # Remove package dir if empty
        if package_dir.exists() and not any(package_dir.iterdir()):
            package_dir.rmdir()

        # What's left is an addon itself if it has a TOC, and otherwise just
        # leftovers such as a README
        if package_dir not in addon_dirs and any(package_dir.glob("*.toc")):
            addon_dirs.insert(0, package_dir)

        return addon_dirs

    def _cleanup_empty_dirs(self, root: Path) -> None:
        """Remove empty directories recursively."""
        if not root.exists():
            return

        for dirpath in sorted(root.rglob("*"), reverse=True):
            if dirpath.is_dir() and not any(dirpath.iterdir()):
                dirpath.rmdir()

    def _replace_keywords(self, addon_dirs: list[Path], version: str) -> None:
        """Replace @keyword@ patterns in TOC files."""
        replacements = {
            "project-version": version,
        }

        for addon_dir in addon_dirs:
            for toc_file in addon_dir.rglob("*.toc"):
                self._replace_in_file(toc_file, replacements)

    def _replace_in_file(self, file_path: Path, replacements: dict[str, str]) -> None:
        """Replace @keyword@ patterns in a file."""
        try:
            content = file_path.read_text(encoding="utf-8-sig")  # Handle BOM
        except UnicodeDecodeError:
            content = file_path.read_text(encoding="latin-1")

        modified = False
        for keyword, value in replacements.items():
            pattern = f"@{keyword}@"
            if pattern in content:
                content = content.replace(pattern, value)
                modified = True

        if modified:
            file_path.write_text(content, encoding="utf-8")
