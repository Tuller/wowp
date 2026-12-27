"""Fetching externals from Git and SVN."""

import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote

from wowp.cache import ExternalsCache
from wowp.console import print_warning
from wowp.ignore import packager_ignore
from wowp.pkgmeta import LATEST_TAG, External, VcsType, parse_ignore_list

# Errors that retrying won't fix: a wrong URL, ref or revision, or denied access
_PERMANENT_ERROR = re.compile(
    r"repository .* not found"
    r"|Remote branch .* not found"
    r"|does not appear to be a git repository"
    r"|could not read Username"  # GitHub's response to a missing repository
    r"|Authentication failed"
    r"|did not match any"  # git checkout of an unknown commit
    r"|E(?:160006|160013|170000|170001|180001|215004):"  # SVN equivalents
    r"|W160013:"  # svn list or cat of a missing path
)

_SVN_PATH_NOT_FOUND = re.compile(r"[EW]160013:|E170000:")

# Splits an SVN URL around its trunk, tags/NAME, or branches/NAME component
_SVN_MARKER = re.compile(
    r"(?P<repo>.*?)/(?:trunk|tags/[^/]+|branches/[^/]+)(?:/(?P<subdir>.*))?$"
)


def build_svn_url(url: str, tag: str | None = None, branch: str | None = None) -> str:
    """
    Point an SVN URL at a tag or branch, keeping any subdirectory.

    build_svn_url("https://example.com/lib/trunk/Sub", tag="1.0")
    -> "https://example.com/lib/tags/1.0/Sub"

    build_svn_url("https://example.com/lib", branch="dev")
    -> "https://example.com/lib/branches/dev"
    """
    if tag:
        marker = f"tags/{tag}"
    elif branch:
        marker = f"branches/{branch}"
    else:
        return url

    match = _SVN_MARKER.match(url)
    if not match:
        return f"{url.rstrip('/')}/{marker}"

    new_url = f"{match['repo']}/{marker}"
    return f"{new_url}/{match['subdir']}" if match["subdir"] else new_url


def split_trunk_url(url: str) -> tuple[str, str] | None:
    """
    Split an SVN trunk URL into (trunk URL, subdirectory), or None if not trunk.

    split_trunk_url("https://example.com/lib/trunk/Sub")
    -> ("https://example.com/lib/trunk", "Sub")
    """
    match = re.match(r"(.*?/trunk)(?:/(.*))?$", url)
    return (match[1], match[2] or "") if match else None


def _shared_trunk_url(external: External) -> str | None:
    """Return the trunk URL an external can share a checkout of, if any."""
    pinned = external.tag or external.branch or external.commit
    if external.vcs_type != VcsType.SVN or pinned:
        return None
    parts = split_trunk_url(external.url)
    return parts[0] if parts else None


def _select_path(root: Path, external: External) -> Path:
    """Return the folder of a checkout that an external's 'path' refers to."""
    if not external.path:
        return root
    selected = root / external.path
    if not selected.is_dir():
        raise RuntimeError(f"Folder '{external.path}' not found in {external.url}")
    return selected


class ExternalFetcher:
    """Fetches external dependencies from Git and SVN."""

    def __init__(self, cache: ExternalsCache, ignore: list[str] | None = None):
        """ignore is the addon's ignore list, which covers its externals too."""
        self.cache = cache
        self.ignore = ignore or []

    def group_externals(self, externals: list[External]) -> list[list[External]]:
        """
        Split externals into fetch batches.

        Unpinned SVN trunk externals sharing a base URL form one batch, fetched with
        a single checkout of the base. Everything else is a batch of one.
        """
        svn_groups: dict[str, list[External]] = {}
        singles: list[External] = []

        for ext in externals:
            base_url = _shared_trunk_url(ext)
            if base_url:
                svn_groups.setdefault(base_url, []).append(ext)
            else:
                singles.append(ext)

        groups = [group for group in svn_groups.values() if len(group) > 1]
        singles.extend(g[0] for g in svn_groups.values() if len(g) == 1)
        return groups + [[ext] for ext in singles]

    def fetch_batch(
        self, batch: list[External], staging_dir: Path, force_refresh: bool = False
    ) -> None:
        """Fetch a batch produced by group_externals into staging_dir."""
        if len(batch) == 1:
            self.fetch(batch[0], staging_dir / batch[0].dest_path, force_refresh)
            return

        base_url = _shared_trunk_url(batch[0])
        assert base_url is not None
        self._fetch_svn_group(base_url, batch, staging_dir, force_refresh)

    def _fetch_svn_group(
        self,
        base_url: str,
        externals: list[External],
        staging_dir: Path,
        force_refresh: bool,
    ) -> None:
        """Fetch a group of externals from the same SVN base."""
        if not force_refresh and all(self.cache.get(ext) for ext in externals):
            for ext in externals:
                self._copy_from_cache(ext, staging_dir / ext.dest_path)
            return

        # Fetch the base repo once
        with tempfile.TemporaryDirectory() as temp_dir:
            base_path = Path(temp_dir) / "base"
            self._svn_checkout(base_url, base_path, max_attempts=5)

            # Copy each subdir and cache it
            for ext in externals:
                subdir = ext.url.removeprefix(base_url).strip("/")
                src_path = base_path / subdir
                if not src_path.exists():
                    raise RuntimeError(f"'{subdir}' not found in {base_url}")

                # A subdirectory's own .pkgmeta comes before the one in trunk
                if (src_path / ".pkgmeta").exists():
                    self._put_in_cache(ext, src_path, src_path / ".pkgmeta")
                else:
                    self._put_in_cache(
                        ext, src_path, base_path / ".pkgmeta", unquote(subdir)
                    )
                self._copy_from_cache(ext, staging_dir / ext.dest_path)

    def fetch(
        self, external: External, dest_dir: Path, force_refresh: bool = False
    ) -> None:
        """Fetch external to destination, using cache if available."""
        # Check cache first
        if not force_refresh and self.cache.get(external):
            self._copy_from_cache(external, dest_dir)
            return

        # Fetch to temp directory, then cache
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir) / "fetch"
            temp_path.mkdir()

            if external.vcs_type == VcsType.GIT:
                self._fetch_git(external, temp_path)
                pkgmeta_path, subdir = temp_path / ".pkgmeta", ""
            else:
                pkgmeta_path, subdir = self._fetch_svn(external, temp_path)

            self._put_in_cache(external, temp_path, pkgmeta_path, subdir)
            self._copy_from_cache(external, dest_dir)

    def _put_in_cache(
        self, external: External, checkout: Path, pkgmeta_path: Path, subdir: str = ""
    ) -> None:
        """
        Cache the used part of a checkout, without what its own .pkgmeta ignores.

        subdir is where the checkout is, relative to the .pkgmeta.
        """
        source = _select_path(checkout, external)
        patterns = []
        if pkgmeta_path.exists():
            try:
                patterns = parse_ignore_list(pkgmeta_path)
            except (ValueError, OSError):
                print_warning(
                    f"Can't read the ignore list in {external.dest_path}'s .pkgmeta, "
                    f"so nothing is left out"
                )

        # As in the packager, patterns must name the folder in use to apply to it
        prefix = PurePosixPath(subdir, external.path or "").as_posix()
        if prefix != ".":
            patterns = [p for p in patterns if p.startswith(f"{prefix}/")]
        self.cache.put(external, source, packager_ignore(patterns, source, prefix))

    def _copy_from_cache(self, external: External, dest_dir: Path) -> None:
        """Copy cached external to destination, without what the addon ignores."""
        cache_path = self.cache.get_cache_path(external)
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        if dest_dir.exists():
            shutil.rmtree(dest_dir)

        # Our metadata is left out as well, since it's hidden
        ignore = packager_ignore(self.ignore, cache_path, external.dest_path)
        shutil.copytree(cache_path, dest_dir, ignore=ignore)

    def _fetch_git(self, external: External, dest_dir: Path) -> None:
        """Clone Git repository."""
        cmd = ["git", "clone", "-q"]

        # Use shallow clone when possible
        if external.tag == LATEST_TAG:
            # Same depth as the BigWigs packager, to pick the same tag. This gets
            # the tags on the default branch's last 50 commits.
            cmd.extend(["--depth", "50"])
        elif external.tag:
            cmd.extend(["--depth", "1", "--branch", external.tag])
        elif external.branch:
            cmd.extend(["--depth", "1", "--branch", external.branch])
        elif not external.commit:
            # No specific ref, shallow clone default branch
            cmd.extend(["--depth", "1"])

        cmd.extend([external.url, str(dest_dir)])

        self._run_with_retry(cmd, f"git clone {external.url}")

        # The clone has the newest tag, or for a (possibly abbreviated) commit the
        # whole history, so either can be checked out directly
        ref = external.commit
        if external.tag == LATEST_TAG:
            ref = self._latest_git_tag(dest_dir)
        if ref:
            self._run_with_retry(
                ["git", "-C", str(dest_dir), "checkout", "-q", ref],
                f"git checkout {ref} from {external.url}",
                max_attempts=1,
            )

        # Clean up .git directory to save space
        git_dir = dest_dir / ".git"
        if git_dir.exists():
            shutil.rmtree(git_dir)

    def _latest_git_tag(self, repo_dir: Path) -> str:
        """Return the ref of a clone's newest tag, or "" if it has no tags."""
        cmd = ["git", "-C", str(repo_dir), "for-each-ref", "refs/tags"]
        cmd += ["--sort=-creatordate", "--count=1", "--format=%(refname)"]
        return self._run_with_retry(cmd, "list git tags", max_attempts=1).strip()

    def _latest_svn_tag(self, url: str) -> str | None:
        """Return the most recently changed tag, or None if there are no tags."""
        match = _SVN_MARKER.match(url)
        repo_url = match["repo"] if match else url.rstrip("/")
        cmd = ["svn", "list", "--xml", "--non-interactive", f"{repo_url}/tags"]
        try:
            listing = self._run_with_retry(cmd, f"svn list {repo_url}/tags")
        except RuntimeError as e:
            if _SVN_PATH_NOT_FOUND.search(str(e)):
                return None
            raise

        revisions = {
            entry.findtext("name", ""): int(entry.find("commit").get("revision"))
            for entry in ET.fromstring(listing).iter("entry")
            if entry.get("kind") == "dir"
        }
        return quote(max(revisions, key=revisions.get)) if revisions else None

    def _fetch_svn(self, external: External, dest_dir: Path) -> tuple[Path, str]:
        """
        Checkout SVN repository.

        Returns the path of its .pkgmeta, which may not exist, and where dest_dir is
        relative to that. A subdirectory without one uses the .pkgmeta from the top of
        its trunk, tag or branch, which is saved next to dest_dir.
        """
        if external.commit:
            try:
                int(external.commit)
            except ValueError:
                raise ValueError(
                    f"SVN revision must be numeric, got: '{external.commit}' "
                    f"for external '{external.dest_path}'"
                )

        tag = external.tag
        if tag == LATEST_TAG:
            tag = self._latest_svn_tag(external.url)
        url = build_svn_url(external.url, tag, external.branch)

        # Without a trunk/tags/branches marker, try /trunk before the URL as given
        urls = [url]
        if not _SVN_MARKER.match(url):
            urls.insert(0, url.rstrip("/") + "/trunk")

        for i, try_url in enumerate(urls):
            try:
                self._svn_checkout(
                    try_url, dest_dir, revision=external.commit, max_attempts=3
                )
                break
            except RuntimeError:
                if i == len(urls) - 1:
                    raise
                # Clean up partial checkout before trying next URL
                if dest_dir.exists():
                    shutil.rmtree(dest_dir)

        match = _SVN_MARKER.match(url)
        subdir = (match["subdir"] or "").strip("/") if match else ""
        pkgmeta_path = dest_dir / ".pkgmeta"
        if not subdir or pkgmeta_path.exists():
            return pkgmeta_path, ""

        # Never write inside dest_dir, where the repository can have put a symlink
        # that leads anywhere
        pkgmeta_path = dest_dir.with_name(f"{dest_dir.name}.pkgmeta")
        top_url = url.rstrip("/").removesuffix(f"/{subdir}")
        cmd = ["svn", "cat", "--non-interactive"]
        if external.commit:
            cmd.append(f"-r{external.commit}")
        cmd.append(f"{top_url}/.pkgmeta")
        try:
            content = self._run_with_retry(cmd, f"svn cat {top_url}/.pkgmeta")
        except RuntimeError as e:
            if not _SVN_PATH_NOT_FOUND.search(str(e)):
                raise
        else:
            pkgmeta_path.write_text(content, encoding="utf-8")
        return pkgmeta_path, unquote(subdir)

    def _svn_checkout(
        self, url: str, dest_dir: Path, max_attempts: int, revision: str | None = None
    ) -> None:
        """Checkout an SVN URL and strip its .svn metadata."""
        cmd = ["svn", "checkout", "-q", "--non-interactive"]
        if revision:
            cmd.append(f"-r{revision}")
        cmd.extend([url, str(dest_dir)])

        self._run_with_retry(
            cmd, f"svn checkout {url}", max_attempts=max_attempts, cleanup_dir=dest_dir
        )

        for svn_dir in dest_dir.rglob(".svn"):
            shutil.rmtree(svn_dir, ignore_errors=True)

    def _run_with_retry(
        self,
        cmd: list[str],
        description: str,
        max_attempts: int = 5,
        cleanup_dir: Path | None = None,
    ) -> str:
        """
        Run a command, retrying failures that may be temporary. Returns its output.

        cleanup_dir is emptied before each retry, to prevent an SVN locked state.
        """
        env = os.environ | {
            "GIT_TERMINAL_PROMPT": "0",  # Fail instead of asking for a login
            "LANGUAGE": "en",  # _PERMANENT_ERROR matches English messages
        }
        for attempt in range(1, max_attempts + 1):
            result = subprocess.run(
                cmd, check=False, capture_output=True, text=True, env=env
            )
            if result.returncode == 0:
                return result.stdout

            message = result.stderr.strip() or f"exit code {result.returncode}"
            if _PERMANENT_ERROR.search(message):
                raise RuntimeError(f"Failed to {description}: {message}")

            if attempt < max_attempts:
                if cleanup_dir and cleanup_dir.exists():
                    shutil.rmtree(cleanup_dir, ignore_errors=True)
                    cleanup_dir.mkdir(parents=True, exist_ok=True)
                delay = 2 ** (attempt - 1)  # Exponential backoff: 1, 2, 4, 8 seconds
                print(f"(failed, retrying in {delay}s)", end=" ", flush=True)
                time.sleep(delay)

        attempts = f" after {max_attempts} attempts" if max_attempts > 1 else ""
        raise RuntimeError(f"Failed to {description}{attempts}: {message}")
