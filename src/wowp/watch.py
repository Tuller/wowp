"""Watch mode: rebuild when source files change."""

from collections.abc import Iterator
from pathlib import Path

import yaml
from watchfiles import Change, watch

from wowp.console import print_error, status
from wowp.deploy import build_and_deploy
from wowp.ignore import IgnoreMatcher, build_ignore_matcher
from wowp.pkgmeta import load_pkgmeta

QUIET_PERIOD_MS = 200  # Rebuild once no changes have arrived for this long
POLL_MS = 100


def watch_changes(source_dir: Path, ignore_matcher: IgnoreMatcher) -> Iterator[bool]:
    """
    Yield regularly, with True when source files changed since the last yield.

    Watching starts at the first next(), and changes made while the caller is busy
    are kept for the following one. Edits to .pkgmeta and .gitignore count as
    changes, and update the ignore rules.
    """
    config_files = {source_dir / ".pkgmeta", source_dir / ".gitignore"}

    def is_source(_change: Change, path_str: str) -> bool:
        path = Path(path_str)
        if path in config_files:
            return True
        return not ignore_matcher.is_ignored(path, is_dir=path.is_dir())

    for changes in watch(
        source_dir,
        watch_filter=is_source,
        step=QUIET_PERIOD_MS,
        rust_timeout=POLL_MS,
        yield_on_timeout=True,
    ):
        if any(Path(path_str) in config_files for _, path_str in changes):
            try:
                ignore_matcher = build_ignore_matcher(
                    source_dir, load_pkgmeta(source_dir)
                )
            except (ValueError, OSError, yaml.YAMLError):
                pass  # Keep the old rules; the rebuild reports the error
        yield bool(changes)


def watch_and_build(
    source_dir: Path, target_dirs: list[Path], force_refresh: bool = False
) -> int:
    """Watch for changes and rebuild automatically."""
    try:
        ignore_matcher = build_ignore_matcher(source_dir, load_pkgmeta(source_dir))
    except (ValueError, OSError, yaml.YAMLError) as e:
        print_error(f"Failed to load .pkgmeta: {e}")
        return 1

    try:
        # Start watching before the initial build, so changes during it are seen
        changes = watch_changes(source_dir, ignore_matcher)
        next(changes)

        if not build_and_deploy(source_dir, target_dirs, force_refresh):
            print_error("Initial build failed. Watching for changes...")
        status("Watching", "for changes... (Ctrl+C to stop)")

        for changed in changes:
            if changed:
                print()
                build_and_deploy(source_dir, target_dirs)
                status("Watching", "for changes... (Ctrl+C to stop)")
    except KeyboardInterrupt:
        print()
        status("Stopped", "")

    return 0
