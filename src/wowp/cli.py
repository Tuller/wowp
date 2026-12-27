"""Command-line interface."""

import argparse
import os
import sys
from importlib.metadata import version
from pathlib import Path

from wowp.cache import ExternalsCache
from wowp.console import print_error, status
from wowp.deploy import build_and_deploy
from wowp.targets import TargetMap, get_target_dirs, load_target_map
from wowp.watch import watch_and_build


def parse_args(target_map: TargetMap) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="wowp",
        description="Build the WoW addon in the current directory and deploy it to "
        "the clients under $WOW_HOME.",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('wowp')}"
    )

    flavors = list(target_map)
    channels = list(
        dict.fromkeys(channel for chans in target_map.values() for channel in chans)
    )

    parser.add_argument(
        "--flavor",
        choices=flavors,
        nargs="+",
        help=f"Target WoW flavors (default: {' '.join(flavors)})",
    )
    parser.add_argument(
        "--channel",
        choices=channels,
        nargs="+",
        help=f"Target release channels (default: {channels[0] if channels else ''})",
    )

    # Convenience flags, e.g. --classic, --ptr
    for flavor in flavors:
        aliases = ["--retail"] if flavor == "mainline" else []
        parser.add_argument(
            *aliases,
            f"--{flavor}",
            action="append_const",
            const=flavor,
            dest="flavor",
            help=f"Shorthand for --flavor {flavor}",
        )
    for channel in channels:
        parser.add_argument(
            f"--{channel}",
            action="append_const",
            const=channel,
            dest="channel",
            help=f"Shorthand for --channel {channel}",
        )

    # Cache management flags
    parser.add_argument(
        "--refresh-externals",
        action="store_true",
        help="Force re-download all external dependencies",
    )
    parser.add_argument(
        "--clear-cache", action="store_true", help="Clear the externals cache and exit"
    )
    parser.add_argument(
        "--cache-info", action="store_true", help="Show cache statistics and exit"
    )

    # Watch mode
    parser.add_argument(
        "--watch",
        "-w",
        action="store_true",
        help="Watch for file changes and rebuild automatically",
    )

    args = parser.parse_args()

    # Apply defaults if no flags were used
    if not args.flavor:
        args.flavor = flavors
    if not args.channel:
        args.channel = channels[:1]

    # Remove duplicates while preserving order
    args.flavor = list(dict.fromkeys(args.flavor))
    args.channel = list(dict.fromkeys(args.channel))

    return args


def format_size(size_bytes: int) -> str:
    """Format bytes as human-readable size."""
    for unit in ["B", "KB", "MB", "GB"]:
        if size_bytes < 1024:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f} TB"


def print_cache_info(cache: ExternalsCache) -> None:
    info = cache.get_cache_info()
    print(f"Cache location: {cache.cache_dir}")
    print(f"Total size: {format_size(info['total_size'])}")
    print(f"Entries: {info['entry_count']}")
    if info["entries"]:
        print("\nCached externals:")
        for entry in sorted(info["entries"], key=lambda e: e.get("url", "")):
            url = entry.get("url", "unknown")
            size = format_size(entry["size"])
            print(f"  {entry['name']}: {size}")
            print(f"    {url}")


def is_addon_dir(path: Path) -> bool:
    return (path / ".pkgmeta").exists() or any(path.glob("*.toc"))


def main() -> int:
    """Run the CLI and return the process exit code."""
    try:
        target_map = load_target_map()
    except (OSError, ValueError) as e:
        print_error(f"Failed to load config: {e}")
        return 1

    args = parse_args(target_map)
    cache = ExternalsCache()

    # Handle cache management commands
    if args.clear_cache:
        cache.clear_all()
        status("Cleared", "cache")
        return 0

    if args.cache_info:
        print_cache_info(cache)
        return 0

    source_dir = Path.cwd()
    if not is_addon_dir(source_dir):
        print_error(
            f"No .pkgmeta or .toc file found in {source_dir}. "
            f"Run wowp from your addon's directory."
        )
        return 1

    # Validate WOW_HOME environment
    wow_home_str = os.environ.get("WOW_HOME")
    if not wow_home_str:
        print_error(
            "WOW_HOME environment variable not set. Please set it to your World of Warcraft installation directory."
        )
        return 1

    wow_home = Path(wow_home_str)
    if not wow_home.exists():
        print_error(f'World of Warcraft directory "{wow_home.absolute()}" not found.')
        return 1

    target_dirs = get_target_dirs(wow_home, args.flavor, args.channel, target_map)
    if not target_dirs:
        print_error(
            "No WoW installations found for the specified flavor/channel combination."
        )
        return 1

    # Watch mode
    if args.watch:
        return watch_and_build(source_dir, target_dirs, args.refresh_externals)

    # Single build mode
    if build_and_deploy(source_dir, target_dirs, args.refresh_externals):
        return 0
    return 1


def cli() -> None:
    sys.exit(main())
