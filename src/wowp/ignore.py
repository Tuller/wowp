"""File filtering: gitignore-style for source files, packager-style for externals."""

import re
from collections.abc import Callable
from fnmatch import fnmatchcase
from pathlib import Path
from typing import NamedTuple

from wowp.pkgmeta import PkgMeta


class _IgnoreRule(NamedTuple):
    is_negation: bool
    regex: re.Pattern[str]
    dir_only: bool


class IgnoreMatcher:
    """Simplified gitignore-style pattern matcher."""

    def __init__(self, patterns: list[str], base_dir: Path):
        self.base_dir = base_dir
        self.rules: list[_IgnoreRule] = []

        for pattern in patterns:
            pattern = pattern.strip()
            if not pattern or pattern.startswith("#"):
                continue
            self._add_pattern(pattern)

    def _add_pattern(self, pattern: str) -> None:
        """Parse and add a pattern rule."""
        is_negation = pattern.startswith("!")
        if is_negation:
            pattern = pattern[1:]

        dir_only = pattern.endswith("/")
        if dir_only:
            pattern = pattern[:-1]

        # Check if pattern is anchored (starts with / or contains /)
        anchored = pattern.startswith("/") or "/" in pattern.rstrip("/")
        pattern = pattern.removeprefix("/")

        regex = self._glob_to_regex(pattern, anchored)
        self.rules.append(_IgnoreRule(is_negation, re.compile(regex), dir_only))

    def _glob_to_regex(self, pattern: str, anchored: bool) -> str:
        """Convert gitignore glob pattern to regex."""
        result = []
        i = 0
        n = len(pattern)

        while i < n:
            c = pattern[i]
            if c == "*":
                # Check for **
                if i + 1 < n and pattern[i + 1] == "*":
                    # ** matches everything including path separators
                    if i + 2 < n and pattern[i + 2] == "/":
                        # **/ matches zero or more directories
                        result.append("(?:.*/)?")
                        i += 3
                        continue
                    else:
                        result.append(".*")
                        i += 2
                        continue
                else:
                    # * matches anything except /
                    result.append("[^/]*")
            elif c == "?":
                result.append("[^/]")
            elif c == "[":
                # Character class - find closing ]
                j = i + 1
                if j < n and pattern[j] == "!":
                    j += 1
                if j < n and pattern[j] == "]":
                    j += 1
                while j < n and pattern[j] != "]":
                    j += 1
                if j < n:
                    char_class = pattern[i : j + 1].replace("!", "^", 1)
                    result.append(char_class)
                    i = j
                else:
                    result.append(re.escape(c))
            elif c == "\\" and i + 1 < n:
                # Backslash makes the next character literal
                i += 1
                result.append(re.escape(pattern[i]))
            elif c in ".^$+{}|()\\":
                result.append("\\" + c)
            else:
                result.append(c)
            i += 1

        regex_pattern = "".join(result)

        if anchored:
            return "^" + regex_pattern + "$"
        else:
            # Match at any path level
            return "(?:^|/)" + regex_pattern + "$"

    def is_ignored(self, path: Path, is_dir: bool = False) -> bool:
        """Check if path, or any directory containing it, should be ignored."""
        try:
            rel_path = path.relative_to(self.base_dir)
        except ValueError:
            return False

        # Always ignore hidden files (starting with .)
        parts = rel_path.parts
        if any(part.startswith(".") for part in parts):
            return True

        # As in git, everything inside an ignored directory is ignored
        for i in range(1, len(parts)):
            if self._matches("/".join(parts[:i]), is_dir=True):
                return True
        return self._matches("/".join(parts), is_dir)

    def _matches(self, path_str: str, is_dir: bool) -> bool:
        """Apply rules in order to a relative, slash-separated path."""
        ignored = False
        for rule in self.rules:
            if rule.dir_only and not is_dir:
                continue
            if rule.regex.search(path_str):
                ignored = not rule.is_negation
        return ignored


def build_ignore_matcher(source_dir: Path, pkgmeta: PkgMeta) -> IgnoreMatcher:
    """Combine .gitignore patterns with the .pkgmeta ignore list."""
    gitignore_path = source_dir / ".gitignore"
    patterns = []
    if gitignore_path.exists():
        patterns = gitignore_path.read_text(encoding="utf-8").splitlines()
    return IgnoreMatcher(patterns + pkgmeta.ignore, source_dir)


def _matches_packager_patterns(path_str: str, patterns: list[str]) -> bool:
    ignored = False
    for pattern in patterns:
        is_negation = pattern.startswith("!")
        glob = pattern.removeprefix("!").strip("/").removesuffix("/*")
        if fnmatchcase(path_str, glob) or fnmatchcase(path_str, f"{glob}/*"):
            ignored = not is_negation
    return ignored


def packager_ignore(
    patterns: list[str], root: Path, prefix: str = ""
) -> Callable[[str, list[str]], set[str]]:
    """
    Return a shutil.copytree ignore function for copying an external from root.

    Patterns match as in the BigWigs packager, where they start at the top of the
    package and * includes slashes. So unlike in IgnoreMatcher, "tests" leaves
    Libs/Lib/tests alone, which the library may need. Hidden files are ignored.

    prefix is where root is, relative to what the patterns are for.
    """

    def ignore(dir_path: str, names: list[str]) -> set[str]:
        base = prefix / Path(dir_path).relative_to(root)
        return {
            name
            for name in names
            if name.startswith(".")
            or _matches_packager_patterns((base / name).as_posix(), patterns)
        }

    return ignore
