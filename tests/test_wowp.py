"""Tests for wowp addon builder."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from wowp.builder import AddonBuilder
from wowp.cache import ExternalsCache
from wowp.cli import main, parse_args
from wowp.fetcher import ExternalFetcher, build_svn_url, split_trunk_url
from wowp.ignore import IgnoreMatcher, build_ignore_matcher, packager_ignore
from wowp.pkgmeta import (
    External,
    PkgMeta,
    VcsType,
    _detect_vcs_type,
    parse_pkgmeta,
)
from wowp.targets import get_target_dirs, load_target_map
from wowp.toc import has_matching_toc, infer_package_name
from wowp.watch import watch_changes

# --- Helpers ---


def write_pkgmeta(tmpdir: Path, content: str) -> Path:
    path = tmpdir / ".pkgmeta"
    path.write_text(content)
    return path


def make_addon(tmpdir: Path, files: dict[str, str]) -> Path:
    """Create a fake addon directory with given files and content."""
    for rel_path, content in files.items():
        p = tmpdir / rel_path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    return tmpdir


# --- PkgMeta Parsing ---


class TestParsePkgMeta:
    """Test .pkgmeta parsing per the BigWigsMods packager spec."""

    def test_simple_string_external(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
externals:
  Libs/LibStub: https://repos.wowace.com/wow/libstub/trunk
""",
        )
        result = parse_pkgmeta(tmp_path / ".pkgmeta")
        assert len(result.externals) == 1
        ext = result.externals[0]
        assert ext.dest_path == "Libs/LibStub"
        assert ext.url == "https://repos.wowace.com/wow/libstub/trunk"
        assert ext.vcs_type == VcsType.SVN
        assert ext.tag is None

    def test_expanded_external_with_tag(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
externals:
  Libs/LibStub:
    url: https://repos.curseforge.com/wow/libstub/trunk
    tag: 1.0
""",
        )
        result = parse_pkgmeta(tmp_path / ".pkgmeta")
        ext = result.externals[0]
        assert ext.tag == "1.0"  # YAML parses 1.0 as float; must be string
        assert ext.branch is None
        assert ext.commit is None

    def test_expanded_external_with_branch(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
externals:
  Libs/LibStub:
    url: https://github.com/user/lib
    branch: develop
""",
        )
        ext = parse_pkgmeta(tmp_path / ".pkgmeta").externals[0]
        assert ext.branch == "develop"
        assert ext.vcs_type == VcsType.GIT

    def test_expanded_external_with_commit(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
externals:
  Libs/LibStub:
    url: https://github.com/user/lib
    commit: abc123def456
""",
        )
        ext = parse_pkgmeta(tmp_path / ".pkgmeta").externals[0]
        assert ext.commit == "abc123def456"

    def test_explicit_type_overrides_detection(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
externals:
  Libs/LibStub:
    url: https://example.com/repo
    type: svn
""",
        )
        ext = parse_pkgmeta(tmp_path / ".pkgmeta").externals[0]
        assert ext.vcs_type == VcsType.SVN

    @pytest.mark.parametrize(
        "external",
        [
            "{url: 'https://example.com/repo', type: hg}",
            "{url: 'https://example.com/repo', type: zip}",
            "https://github.com/user/lib/releases/download/v1/lib.zip",
        ],
    )
    def test_unsupported_type_rejected(self, tmp_path, external):
        path = write_pkgmeta(tmp_path, f"externals:\n  Libs/X: {external}\n")
        with pytest.raises(ValueError, match="'Libs/X': type '(hg|zip)' is not supp"):
            parse_pkgmeta(path)

    @pytest.mark.parametrize(
        ("value", "expected"), [("Lib/Core/", "Lib/Core"), (".", None), ("1.0", "1.0")]
    )
    def test_external_path(self, tmp_path, value, expected):
        path = write_pkgmeta(
            tmp_path,
            f"externals:\n  X: {{url: 'https://example.com/x', path: {value}}}\n",
        )
        assert parse_pkgmeta(path).externals[0].path == expected

    @pytest.mark.parametrize(
        ("external", "url", "folder"),
        [
            ("https://example.com/a.git/Lib", "https://example.com/a.git", "Lib"),
            ("https://example.com/a.git/trunk", "https://example.com/a.git", "trunk"),
            ("https://github.com/u/a/Lib/Core", "https://github.com/u/a", "Lib/Core"),
            (
                "{url: 'https://example.com/a.git/Lib', path: Core}",
                "https://example.com/a.git",
                "Lib/Core",
            ),
            (
                "https://repos.curseforge.com/wow/a/Lib",
                "https://repos.curseforge.com/wow/a",
                "Lib",
            ),
            ("https://github.com/u/a.git", "https://github.com/u/a.git", None),
            ("https://github.com/u/a/", "https://github.com/u/a/", None),
            ("https://gitlab.com/u/group/a", "https://gitlab.com/u/group/a", None),
        ],
    )
    def test_git_url_with_folder(self, tmp_path, external, url, folder):
        path = write_pkgmeta(tmp_path, f"externals:\n  Libs/X: {external}\n")
        ext = parse_pkgmeta(path).externals[0]
        assert (ext.vcs_type, ext.url, ext.path) == (VcsType.GIT, url, folder)

    @pytest.mark.parametrize("value", ["../other", "/etc", "a/../../b"])
    def test_external_path_outside_repo_rejected(self, tmp_path, value):
        path = write_pkgmeta(
            tmp_path,
            f"externals:\n  X: {{url: 'https://example.com/x', path: {value}}}\n",
        )
        with pytest.raises(ValueError, match="inside the repository"):
            parse_pkgmeta(path)

    @pytest.mark.parametrize(
        "path", ["../X", "Libs/../../X", "/X", ".", "", "..\\\\X", "C:/X", "\\\\X"]
    )
    def test_paths_outside_package_rejected(self, tmp_path, path):
        for content in (
            f'externals: {{"{path}": "https://example.com/x"}}',
            f'move-folders: {{"{path}": "X"}}',
            f'move-folders: {{"X": "{path}"}}',
        ):
            pkgmeta = write_pkgmeta(tmp_path, content)
            with pytest.raises(ValueError, match="inside the package"):
                parse_pkgmeta(pkgmeta)

    @pytest.mark.parametrize("name", ["..", ".", "../X", "/X", "A/B", "A\\B", "C:X"])
    def test_package_as_path_rejected(self, tmp_path, name):
        pkgmeta = write_pkgmeta(tmp_path, f"package-as: '{name}'")
        with pytest.raises(ValueError, match="must be a folder name"):
            parse_pkgmeta(pkgmeta)

    @pytest.mark.parametrize("key", ["url", "tag", "branch", "commit"])
    def test_option_like_values_rejected(self, tmp_path, key):
        external = {"url": "https://example.com/x"} | {key: "--upload-pack=x"}
        pkgmeta = write_pkgmeta(
            tmp_path, json.dumps({"externals": {"Libs/X": external}})
        )
        with pytest.raises(ValueError, match=f"'{key}' cannot start with '-'"):
            parse_pkgmeta(pkgmeta)

    def test_multiple_version_specifiers_rejected(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
externals:
  Libs/LibStub:
    url: https://example.com/lib
    tag: 1.0
    branch: develop
""",
        )
        with pytest.raises(ValueError, match="Cannot specify multiple"):
            parse_pkgmeta(tmp_path / ".pkgmeta")

    def test_empty_url_rejected(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
externals:
  Libs/LibStub:
    url: ""
    tag: 1.0
""",
        )
        with pytest.raises(ValueError, match="'url' field is required"):
            parse_pkgmeta(tmp_path / ".pkgmeta")

    def test_missing_url_rejected(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
externals:
  Libs/LibStub:
    tag: 1.0
""",
        )
        with pytest.raises(ValueError, match="'url' field is required"):
            parse_pkgmeta(tmp_path / ".pkgmeta")

    def test_package_as(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
package-as: MyAddon
""",
        )
        result = parse_pkgmeta(tmp_path / ".pkgmeta")
        assert result.package_as == "MyAddon"

    def test_move_folders(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
package-as: MyAddon
move-folders:
  MyAddon/Libs: MyAddon_Libs
  MyAddon/Options: MyAddon_Options
""",
        )
        result = parse_pkgmeta(tmp_path / ".pkgmeta")
        assert result.move_folders == {
            "MyAddon/Libs": "MyAddon_Libs",
            "MyAddon/Options": "MyAddon_Options",
        }

    def test_ignore_list(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
ignore:
  - CHANGELOG.md
  - tests
  - "*.txt"
""",
        )
        result = parse_pkgmeta(tmp_path / ".pkgmeta")
        assert result.ignore == ["CHANGELOG.md", "tests", "*.txt"]

    def test_empty_pkgmeta(self, tmp_path):
        write_pkgmeta(tmp_path, "")
        result = parse_pkgmeta(tmp_path / ".pkgmeta")
        assert result.externals == []
        assert result.move_folders == {}
        assert result.ignore == []
        assert result.package_as == ""

    @pytest.mark.parametrize(
        "content",
        [
            "package-as",
            "externals: Libs",
            "externals:\n  Libs/LibStub:",
            "externals:\n  Libs/LibStub:\n    url: 5",
            "move-folders:\n  MyAddon/Options:",
            "ignore: docs",
            "ignore:\n  -",
        ],
    )
    def test_unfinished_pkgmeta_is_a_clean_error(self, tmp_path, content):
        write_pkgmeta(tmp_path, content)
        with pytest.raises(ValueError):
            parse_pkgmeta(tmp_path / ".pkgmeta")

    def test_multiple_externals(self, tmp_path):
        write_pkgmeta(
            tmp_path,
            """
externals:
  Libs/LibStub: https://repos.wowace.com/wow/libstub/trunk
  Libs/CallbackHandler:
    url: https://repos.wowace.com/wow/callbackhandler/trunk
    tag: 1.0
  Libs/AceAddon:
    url: https://github.com/user/ace
    branch: main
""",
        )
        result = parse_pkgmeta(tmp_path / ".pkgmeta")
        assert len(result.externals) == 3


# --- VCS Type Detection ---


class TestVcsTypeDetection:
    def test_git_urls(self):
        assert _detect_vcs_type("https://github.com/user/repo") == VcsType.GIT
        assert _detect_vcs_type("https://gitlab.com/user/repo") == VcsType.GIT
        assert _detect_vcs_type("https://example.com/repo.git") == VcsType.GIT
        assert _detect_vcs_type("https://repos.wowace.com/wow/lib") == VcsType.GIT
        assert _detect_vcs_type("https://repos.curseforge.com/wow/lib") == VcsType.GIT

    def test_svn_urls(self):
        assert _detect_vcs_type("https://example.com/repo/trunk") == VcsType.SVN
        assert _detect_vcs_type("https://example.com/repo/trunk/") == VcsType.SVN
        assert _detect_vcs_type("https://example.com/repo/tags/1.0") == VcsType.SVN
        assert _detect_vcs_type("https://example.com/repo/branches/dev") == VcsType.SVN

    def test_unknown_defaults_to_git(self):
        assert _detect_vcs_type("https://example.com/something") == VcsType.GIT


# --- SVN URL Building ---


class TestSvnUrlBuilding:
    @pytest.fixture
    def fetcher(self):
        return ExternalFetcher(ExternalsCache())

    def test_trunk_to_tag(self):
        assert (
            build_svn_url("https://example.com/lib/trunk", tag="1.0")
            == "https://example.com/lib/tags/1.0"
        )

    def test_trunk_to_branch(self):
        assert (
            build_svn_url("https://example.com/lib/trunk", branch="dev")
            == "https://example.com/lib/branches/dev"
        )

    def test_preserves_subdirectory(self):
        assert (
            build_svn_url("https://example.com/lib/trunk/Sub", tag="1.0")
            == "https://example.com/lib/tags/1.0/Sub"
        )

    def test_replaces_existing_tag(self):
        assert (
            build_svn_url("https://example.com/lib/tags/old", tag="new")
            == "https://example.com/lib/tags/new"
        )

    def test_no_marker_appends(self):
        assert (
            build_svn_url("https://example.com/lib", tag="1.0")
            == "https://example.com/lib/tags/1.0"
        )

    def test_unchanged_without_tag_or_branch(self):
        url = "https://example.com/lib/tags/1.0"
        assert build_svn_url(url) == url

    def test_split_trunk_url(self):
        base = "https://example.com/lib/trunk"
        assert split_trunk_url(base) == (base, "")
        assert split_trunk_url(f"{base}/") == (base, "")
        assert split_trunk_url(f"{base}/Lib/Core") == (base, "Lib/Core")
        assert split_trunk_url("https://example.com/lib/tags/1.0/Sub") is None
        assert split_trunk_url("https://example.com/trunks/lib") is None

    def test_checkout_command_and_trunk_fallback(self, fetcher, tmp_path, monkeypatch):
        """URLs without a marker try /trunk first, then the URL as given."""
        commands = []

        def fake_run(cmd, *args, **kwargs):
            commands.append(cmd)
            if cmd[-2].endswith("/trunk"):
                raise RuntimeError("no trunk")

        monkeypatch.setattr(fetcher, "_run_with_retry", fake_run)
        url, dest = "https://example.com/lib", tmp_path / "out"
        fetcher._fetch_svn(External("Libs/X", url, VcsType.SVN, commit="42"), dest)

        prefix = ["svn", "checkout", "-q", "--non-interactive", "-r42"]
        assert commands == [
            [*prefix, f"{url}/trunk", str(dest)],
            [*prefix, url, str(dest)],
        ]

    def test_svn_non_numeric_revision_rejected(self, fetcher, tmp_path):
        ext = External(
            dest_path="Libs/LibStub",
            url="https://example.com/lib/trunk",
            vcs_type=VcsType.SVN,
            commit="not-a-number",
        )
        with pytest.raises(ValueError, match="SVN revision must be numeric"):
            fetcher._fetch_svn(ext, tmp_path / "out")

    def test_groups_unpinned_trunk_externals(self, fetcher):
        base = "https://example.com/lib/trunk"
        a = External("Libs/A", f"{base}/A", VcsType.SVN)
        b = External("Libs/B", f"{base}/B", VcsType.SVN)
        pinned = External("Libs/C", f"{base}/C", VcsType.SVN, commit="1234")
        tagged = External("Libs/D", f"{base}/D", VcsType.SVN, tag="1.0")
        git = External("Libs/E", "https://github.com/x/e.git", VcsType.GIT)

        batches = fetcher.group_externals([a, pinned, b, tagged, git])
        assert batches == [[a, b], [pinned], [tagged], [git]]

    def test_group_missing_subdir_raises(self, tmp_path, monkeypatch):
        fetcher = ExternalFetcher(ExternalsCache(cache_dir=tmp_path / "cache"))
        base = "https://example.com/lib/trunk"
        batch = [
            External("Libs/A", f"{base}/A", VcsType.SVN),
            External("Libs/Typo", f"{base}/Typo", VcsType.SVN),
        ]

        def fake_checkout(cmd, *args, **kwargs):
            (Path(cmd[-1]) / "A").mkdir(parents=True)

        monkeypatch.setattr(fetcher, "_run_with_retry", fake_checkout)
        with pytest.raises(RuntimeError, match="'Typo' not found"):
            fetcher.fetch_batch(batch, tmp_path / "staging")


class TestRunWithRetry:
    @pytest.fixture
    def sleeps(self, monkeypatch):
        sleeps = []
        monkeypatch.setattr("wowp.fetcher.time.sleep", sleeps.append)
        return sleeps

    @pytest.fixture
    def fetcher(self, tmp_path):
        return ExternalFetcher(ExternalsCache(cache_dir=tmp_path / "cache"))

    @pytest.mark.parametrize(
        "message",
        [
            "fatal: repository 'https://example.com/x/' not found",
            "fatal: Remote branch nope not found in upstream origin",
            (
                "fatal: could not read Username for 'https://github.com': "
                "terminal prompts disabled"
            ),
            (
                "svn: E170013: Unable to connect to a repository at URL 'x'\n"
                "svn: E160013: '/x/trunk' path not found"
            ),
            "svn: E160006: No such revision 999",
        ],
    )
    def test_permanent_errors_fail_at_once(self, fetcher, sleeps, message):
        cmd = [sys.executable, "-c", "import sys; sys.exit(sys.argv[1])", message]
        with pytest.raises(RuntimeError) as e:
            fetcher._run_with_retry(cmd, "fetch x")
        assert str(e.value) == f"Failed to fetch x: {message}"
        assert sleeps == []

    @pytest.mark.parametrize(
        "message",
        [
            "fatal: unable to access 'x': Could not resolve host: example.com",
            (
                "svn: E170013: Unable to connect to a repository at URL 'x'\n"
                "svn: E670002: Name or service not known"
            ),
        ],
    )
    def test_network_errors_are_retried(self, fetcher, sleeps, capsys, message):
        cmd = [sys.executable, "-c", "import sys; sys.exit(sys.argv[1])", message]
        with pytest.raises(RuntimeError, match="after 3 attempts"):
            fetcher._run_with_retry(cmd, "fetch x", max_attempts=3)
        assert sleeps == [1, 2]
        assert "retrying in 2s" in capsys.readouterr().out

    def test_missing_git_repo_fails_at_once(self, fetcher, sleeps, tmp_path):
        url = f"file://{tmp_path / 'missing'}"
        with pytest.raises(RuntimeError, match="git clone"):
            fetcher.fetch(External("Libs/X", url, VcsType.GIT), tmp_path / "out")
        assert sleeps == []


# --- Fetching from real repositories ---


def run(*cmd, cwd=None, **env):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, env=os.environ | env)


@pytest.fixture
def fetch(tmp_path):
    """Return a function that fetches an external and lists its files."""
    fetcher = ExternalFetcher(ExternalsCache(cache_dir=tmp_path / "cache"))

    def _fetch(*args, **kwargs):
        dest = tmp_path / "out"
        fetcher.fetch(External("Libs/X", *args, **kwargs), dest)
        return {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}

    return _fetch


class TestFetchGit:
    @pytest.fixture
    def repo(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        run("git", "init", "-q", cwd=repo)
        return repo

    def commit(self, repo, filename, day, tag=None):
        make_addon(repo, {filename: "x"})
        date = f"2024-01-{day:02}T00:00:00Z"
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        git += ["-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]
        run("git", "add", ".", cwd=repo)
        run(*git, "commit", "-qm", "x", cwd=repo, GIT_COMMITTER_DATE=date)
        if tag:
            run(*git, "tag", tag, cwd=repo)

    def test_latest_tag_is_newest_by_date(self, repo, fetch):
        self.commit(repo, "a.lua", 1, tag="v9")
        self.commit(repo, "b.lua", 2, tag="v10")
        self.commit(repo, "untagged.lua", 3)
        url = f"file://{repo}"
        assert fetch(url, VcsType.GIT, tag="latest") == {"a.lua", "b.lua"}

    def test_latest_tag_ignores_tags_over_50_commits_old(self, repo, fetch):
        """The packager does the same, and uses HEAD instead."""
        self.commit(repo, "a.lua", 1, tag="v1")
        for i in range(50):
            self.commit(repo, f"{i}.lua", 2)
        assert len(fetch(f"file://{repo}", VcsType.GIT, tag="latest")) == 51

    def test_latest_tag_without_tags_uses_head(self, repo, fetch):
        self.commit(repo, "a.lua", 1)
        assert fetch(f"file://{repo}", VcsType.GIT, tag="latest") == {"a.lua"}

    def test_path(self, repo, fetch):
        self.commit(repo, "Lib/a.lua", 1)
        self.commit(repo, "README.md", 2)
        url = f"file://{repo}"
        assert fetch(url, VcsType.GIT) == {"Lib/a.lua", "README.md"}
        assert fetch(url, VcsType.GIT, path="Lib") == {"a.lua"}
        with pytest.raises(RuntimeError, match="'Typo' not found"):
            fetch(url, VcsType.GIT, path="Typo")

    @pytest.fixture
    def ignore_repo(self, repo):
        files = ["Lib/a.lua", "Lib/tests/t.lua", "Lib/.luacheckrc", "tests/t.lua"]
        make_addon(repo, dict.fromkeys([*files, "Lib/b.txt"], "x"))
        make_addon(
            repo,
            {".pkgmeta": "ignore: [tests, Lib/tests, '*.txt']\nexternals: {X: x.zip}"},
        )
        self.commit(repo, "README.md", 1)
        return f"file://{repo}"

    def test_external_pkgmeta_ignore_list(self, ignore_repo, fetch):
        assert fetch(ignore_repo, VcsType.GIT) == {"Lib/a.lua", "README.md"}
        # Only patterns that name the folder apply within it
        assert fetch(ignore_repo, VcsType.GIT, path="Lib") == {"a.lua", "b.txt"}

    def test_unreadable_external_pkgmeta_only_warns(self, repo, fetch, capsys):
        make_addon(repo, {".pkgmeta": "ignore:\n\t- tests\n"})
        self.commit(repo, "a.lua", 1)
        assert fetch(f"file://{repo}", VcsType.GIT) == {"a.lua"}
        assert "Libs/X's .pkgmeta" in capsys.readouterr().err

    def test_addon_ignore_list_covers_externals(
        self, tmp_path, repo, monkeypatch, capsys
    ):
        cache = ExternalsCache(cache_dir=tmp_path / "cache")
        monkeypatch.setattr("wowp.builder.ExternalsCache", lambda: cache)
        make_addon(repo, dict.fromkeys(["a.lua", "Core.lua", "docs/x.md"], "x"))
        self.commit(repo, "tests/t.lua", 1)

        def build(name, ignore):
            source = make_addon(
                tmp_path / "MyAddon",
                {
                    "MyAddon.toc": "x",
                    "Core.lua": "x",
                    ".gitignore": "Libs/",
                    ".pkgmeta": f"ignore: {ignore}\n"
                    f"externals:\n  Libs/X: 'file://{repo}'\n",
                },
            )
            [addon] = AddonBuilder(source, tmp_path / name).build()
            return {
                p.relative_to(addon).as_posix() for p in addon.rglob("*") if p.is_file()
            }

        # Core.lua means only the addon's own
        assert build("one", "[Core.lua, Libs/X/tests, '*.md']") == {
            "MyAddon.toc",
            "Libs/X/a.lua",
            "Libs/X/Core.lua",
        }
        # Editing the list applies to externals that are already cached
        shutil.rmtree(repo)
        assert "Libs/X/tests/t.lua" in build("two", "[]")


@pytest.mark.skipif(not shutil.which("svnadmin"), reason="needs svn")
class TestFetchSvn:
    @pytest.fixture
    def url(self, tmp_path):
        run("svnadmin", "create", str(tmp_path / "repo"))
        url = f"file://{tmp_path / 'repo'}"
        run("svn", "mkdir", "-qm", "x", "--parents", f"{url}/trunk/Lib")
        self.add(tmp_path, f"{url}/trunk/Lib/a.lua")
        return url

    def add(self, tmp_path, url, content="x"):
        (tmp_path / "file").write_text(content)
        run("svn", "import", "-qm", "x", str(tmp_path / "file"), url)

    def test_latest_tag(self, tmp_path, url, fetch):
        run("svn", "mkdir", "-qm", "x", f"{url}/tags")
        run("svn", "cp", "-qm", "x", f"{url}/trunk", f"{url}/tags/v9")
        self.add(tmp_path, f"{url}/trunk/Lib/b.lua")
        run("svn", "cp", "-qm", "x", f"{url}/trunk", f"{url}/tags/v10 beta")
        self.add(tmp_path, f"{url}/trunk/Lib/untagged.lua")

        expected = {"a.lua", "b.lua"}
        assert fetch(f"{url}/trunk/Lib", VcsType.SVN, tag="latest") == expected
        assert fetch(url, VcsType.SVN, tag="latest", path="Lib") == expected

    @pytest.mark.parametrize("empty_tags_dir", [True, False])
    def test_latest_tag_without_tags_uses_trunk(self, url, fetch, empty_tags_dir):
        if empty_tags_dir:
            run("svn", "mkdir", "-qm", "x", f"{url}/tags")
        assert fetch(f"{url}/trunk", VcsType.SVN, tag="latest") == {"Lib/a.lua"}

    def test_subdirectory_uses_top_level_pkgmeta(self, tmp_path, url, fetch):
        self.add(tmp_path, f"{url}/trunk/.pkgmeta", "ignore: [Lib/tests]")
        run("svn", "mkdir", "-qm", "x", f"{url}/trunk/Lib/tests")
        self.add(tmp_path, f"{url}/trunk/Lib/tests/t.lua")
        assert fetch(f"{url}/trunk/Lib", VcsType.SVN) == {"a.lua"}
        assert fetch(f"{url}/trunk/Lib/", VcsType.SVN, commit="5") == {"a.lua"}

        fetcher = ExternalFetcher(ExternalsCache(cache_dir=tmp_path / "cache2"))
        batch = [
            External(name, f"{url}/trunk/Lib", VcsType.SVN) for name in ("One", "Two")
        ]
        fetcher.fetch_batch(batch, tmp_path / "shared")
        assert [p.name for p in (tmp_path / "shared/Two").iterdir()] == ["a.lua"]

    def test_pkgmeta_symlink_is_not_written_through(self, tmp_path, url, fetch):
        """A repository must not be able to create files outside its checkout."""
        self.add(tmp_path, f"{url}/trunk/.pkgmeta", "ignore: [Lib/b.lua]")
        self.add(tmp_path, f"{url}/trunk/Lib/b.lua")
        target, checkout = tmp_path / "planted", tmp_path / "checkout"
        run("svn", "checkout", "-q", f"{url}/trunk/Lib", str(checkout))
        (checkout / ".pkgmeta").symlink_to(target)
        run("svn", "add", "-q", ".pkgmeta", cwd=checkout)
        run("svn", "commit", "-qm", "x", cwd=checkout)

        assert fetch(f"{url}/trunk/Lib", VcsType.SVN) == {"a.lua"}
        assert not target.exists()

    def test_path_in_shared_checkout(self, tmp_path, url):
        fetcher = ExternalFetcher(ExternalsCache(cache_dir=tmp_path / "cache"))
        batch = [
            External("All", f"{url}/trunk", VcsType.SVN),
            External("Lib", f"{url}/trunk", VcsType.SVN, path="Lib"),
        ]
        assert fetcher.group_externals(batch) == [batch]
        for _ in range(2):  # fetched, then from the cache
            fetcher.fetch_batch(batch, tmp_path / "out")
            assert (tmp_path / "out/All/Lib/a.lua").exists()
            assert (tmp_path / "out/Lib/a.lua").exists()


# --- Cache Key Generation ---


class TestCacheKeys:
    def test_different_tags_different_keys(self):
        cache = ExternalsCache()
        ext1 = External("Libs/X", "https://example.com/lib", VcsType.GIT, tag="1.0")
        ext2 = External("Libs/X", "https://example.com/lib", VcsType.GIT, tag="2.0")
        assert cache.get_cache_key(ext1) != cache.get_cache_key(ext2)

    def test_tag_vs_branch_different_keys(self):
        cache = ExternalsCache()
        ext_tag = External("Libs/X", "https://example.com/lib", VcsType.GIT, tag="v1")
        ext_branch = External(
            "Libs/X", "https://example.com/lib", VcsType.GIT, branch="v1"
        )
        assert cache.get_cache_key(ext_tag) != cache.get_cache_key(ext_branch)

    @pytest.mark.parametrize("key", ["tag", "branch", "commit"])
    def test_entry_is_always_directly_in_cache_dir(self, tmp_path, key):
        cache = ExternalsCache(cache_dir=tmp_path)
        for ref in ("release/1.0", "x/../../../y"):
            ext = External("X", "https://example.com/x", VcsType.GIT, **{key: ref})
            path = cache.get_cache_path(ext)
            assert path.resolve().parent == tmp_path.resolve()

    def test_different_paths_different_keys(self):
        cache = ExternalsCache()
        keys = {
            cache.get_cache_key(
                External("Libs/X", "https://example.com/lib", VcsType.GIT, path=path)
            )
            for path in (None, "a/b", "a-b")
        }
        assert len(keys) == 3

    def test_no_version_specifier_has_no_suffix(self):
        cache = ExternalsCache()
        ext = External("Libs/X", "https://example.com/lib/trunk", VcsType.SVN)
        key = cache.get_cache_key(ext)
        assert "_tag-" not in key
        assert "_branch-" not in key
        assert "_commit-" not in key


# --- Cache Lifecycle ---


class TestCacheLifecycle:
    def test_put_and_get(self, tmp_path):
        cache = ExternalsCache(cache_dir=tmp_path / "cache")
        ext = External("Libs/X", "https://example.com/lib", VcsType.GIT, tag="1.0")

        # Create source content
        src = tmp_path / "src"
        src.mkdir()
        (src / "init.lua").write_text("-- hello")

        cache.put(ext, src)
        result = cache.get(ext)
        assert result is not None
        assert (result / "init.lua").read_text() == "-- hello"

    def test_tagged_external_never_stale(self, tmp_path):
        cache = ExternalsCache(cache_dir=tmp_path / "cache")
        ext = External("Libs/X", "https://example.com/lib", VcsType.GIT, tag="1.0")

        src = tmp_path / "src"
        src.mkdir()
        (src / "file.lua").write_text("x")
        cache.put(ext, src)

        # Backdate the metadata
        meta_path = cache.get_meta_path(ext)
        meta = json.loads(meta_path.read_text())
        meta["fetched_at"] = time.time() - 100 * 3600  # 100 hours ago
        meta_path.write_text(json.dumps(meta))

        assert not cache.is_stale(ext)

    @pytest.mark.parametrize("tag", [None, "latest"])
    def test_unpinned_external_goes_stale(self, tmp_path, tag):
        cache = ExternalsCache(cache_dir=tmp_path / "cache")
        ext = External("Libs/X", "https://example.com/lib/trunk", VcsType.SVN, tag=tag)

        src = tmp_path / "src"
        src.mkdir()
        (src / "file.lua").write_text("x")
        cache.put(ext, src)

        # Backdate the metadata
        meta_path = cache.get_meta_path(ext)
        meta = json.loads(meta_path.read_text())
        meta["fetched_at"] = time.time() - 100 * 3600
        meta_path.write_text(json.dumps(meta))

        assert cache.is_stale(ext)

    def test_entry_in_old_format_is_replaced(self, tmp_path):
        cache = ExternalsCache(cache_dir=tmp_path / "cache")
        ext = External("Libs/X", "https://example.com/lib", VcsType.GIT, tag="1.0")
        cache.put(ext, make_addon(tmp_path / "src", {"file.lua": "x"}))
        assert cache.get(ext)
        meta = json.loads(cache.get_meta_path(ext).read_text())
        del meta["format"]
        cache.get_meta_path(ext).write_text(json.dumps(meta))
        assert cache.get(ext) is None

    def test_clear_all(self, tmp_path):
        cache = ExternalsCache(cache_dir=tmp_path / "cache")
        ext = External("Libs/X", "https://example.com/lib", VcsType.GIT, tag="1.0")

        src = tmp_path / "src"
        src.mkdir()
        (src / "file.lua").write_text("x")
        cache.put(ext, src)

        cache.clear_all()
        assert not (tmp_path / "cache").exists()


# --- IgnoreMatcher ---


class TestIgnoreMatcher:
    def test_hidden_files_always_ignored(self, tmp_path):
        matcher = IgnoreMatcher([], tmp_path)
        assert matcher.is_ignored(tmp_path / ".git" / "config")
        assert matcher.is_ignored(tmp_path / ".gitignore")
        assert not matcher.is_ignored(tmp_path / "MyAddon.lua")

    def test_simple_filename_pattern(self, tmp_path):
        matcher = IgnoreMatcher(["*.txt"], tmp_path)
        assert matcher.is_ignored(tmp_path / "README.txt")
        assert matcher.is_ignored(tmp_path / "sub" / "notes.txt")
        assert not matcher.is_ignored(tmp_path / "MyAddon.lua")

    def test_directory_only_pattern(self, tmp_path):
        matcher = IgnoreMatcher(["build/"], tmp_path)
        assert matcher.is_ignored(tmp_path / "build", is_dir=True)
        assert not matcher.is_ignored(tmp_path / "build", is_dir=False)

    def test_anchored_pattern(self, tmp_path):
        matcher = IgnoreMatcher(["/README.md"], tmp_path)
        assert matcher.is_ignored(tmp_path / "README.md")
        assert not matcher.is_ignored(tmp_path / "sub" / "README.md")

    def test_unanchored_pattern_matches_any_depth(self, tmp_path):
        matcher = IgnoreMatcher(["*.log"], tmp_path)
        assert matcher.is_ignored(tmp_path / "error.log")
        assert matcher.is_ignored(tmp_path / "deep" / "nested" / "error.log")

    def test_negation_pattern(self, tmp_path):
        matcher = IgnoreMatcher(["*.txt", "!important.txt"], tmp_path)
        assert matcher.is_ignored(tmp_path / "junk.txt")
        assert not matcher.is_ignored(tmp_path / "important.txt")

    def test_doublestar_pattern(self, tmp_path):
        matcher = IgnoreMatcher(["**/test_*.py"], tmp_path)
        assert matcher.is_ignored(tmp_path / "test_foo.py")
        assert matcher.is_ignored(tmp_path / "tests" / "test_foo.py")
        assert not matcher.is_ignored(tmp_path / "foo.py")

    def test_path_outside_base_not_ignored(self, tmp_path):
        matcher = IgnoreMatcher(["*"], tmp_path / "sub")
        assert not matcher.is_ignored(tmp_path / "outside.txt")

    def test_files_inside_ignored_directory(self, tmp_path):
        matcher = IgnoreMatcher(["libs/", "docs"], tmp_path)
        assert matcher.is_ignored(tmp_path / "libs" / "x.lua")
        assert matcher.is_ignored(tmp_path / "docs" / "deep" / "x.txt")
        assert not matcher.is_ignored(tmp_path / "src" / "libs.lua")

    def test_hidden_base_dir_not_ignored(self, tmp_path):
        base = tmp_path / ".local" / "MyAddon"
        matcher = IgnoreMatcher([], base)
        assert not matcher.is_ignored(base / "MyAddon.lua")

    def test_build_ignore_matcher_merges_sources(self, tmp_path):
        (tmp_path / ".gitignore").write_text("*.pyc\n__pycache__/\n")
        pkgmeta = PkgMeta(ignore=["README.md", "tests"])
        matcher = build_ignore_matcher(tmp_path, pkgmeta)
        assert matcher.is_ignored(tmp_path / "module.pyc")
        assert matcher.is_ignored(tmp_path / "__pycache__", is_dir=True)
        assert matcher.is_ignored(tmp_path / "README.md")
        assert matcher.is_ignored(tmp_path / "tests" / "test_x.lua")
        assert not matcher.is_ignored(tmp_path / "module.py")

    def test_comment_and_blank_lines_skipped(self, tmp_path):
        matcher = IgnoreMatcher(["# comment", "", "  ", "*.log"], tmp_path)
        assert len(matcher.rules) == 1
        assert matcher.is_ignored(tmp_path / "debug.log")

    def test_matches_git(self, tmp_path):
        """Compare against git check-ignore, including re-inclusion rules."""
        patterns = [
            "*.log",
            "!keep.log",
            "docs/",
            "!docs/keep.md",
            "/root.txt",
            "a/**/z.lua",
            "gen/**",
            "!gen/keep.lua",
            "art/*",
            "!art/keep.tga",
            "[!a-y]x.lua",
            r"\#hash.lua",
        ]
        files = [
            "x.log",
            "keep.log",
            "docs/keep.md",
            "root.txt",
            "sub/root.txt",
            "a/z.lua",
            "a/b/c/z.lua",
            "gen/keep.lua",
            "gen/other.lua",
            "art/keep.tga",
            "art/other.tga",
            "zx.lua",
            "bx.lua",
            "#hash.lua",
        ]
        make_addon(tmp_path, dict.fromkeys(files, ""))
        (tmp_path / ".gitignore").write_text("\n".join(patterns))
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        listed = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()

        matcher = build_ignore_matcher(tmp_path, PkgMeta())
        kept = {f for f in files if not matcher.is_ignored(tmp_path / f)}
        assert kept == set(listed) - {".gitignore"}


class TestPackagerIgnore:
    @pytest.mark.parametrize(
        ("patterns", "ignored"),
        [
            (["tests"], set()),
            (["Libs/X/tests"], {"tests"}),
            (["Libs/X/tests/"], {"tests"}),
            (["Libs/X/tests/*"], {"tests"}),
            (["*/tests"], {"tests"}),
            (["*.txt"], {"a.txt"}),
            (["*.txt", "!Libs/X/a.txt"], set()),
            (["Libs"], {"tests", "a.txt", "a.lua"}),
        ],
    )
    def test_patterns(self, tmp_path, patterns, ignored):
        ignore = packager_ignore(patterns, tmp_path, "Libs/X")
        names = ["tests", "a.txt", "a.lua", ".github"]
        assert ignore(str(tmp_path), names) == ignored | {".github"}


# --- Watch Mode ---


class TestWatchChanges:
    @pytest.fixture
    def source(self, tmp_path):
        return make_addon(tmp_path, {"MyAddon.lua": "x", "docs/guide.md": "x"})

    @pytest.fixture
    def changed(self, source):
        """Return a function reporting whether a change arrives within a second."""
        changes = watch_changes(source, IgnoreMatcher(["docs/"], source))
        while next(changes):  # start watching, and drain events from setup
            pass

        def _changed():
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                if next(changes):
                    return True
            return False

        yield _changed
        changes.close()

    def test_change_while_caller_is_busy_is_kept(self, source, changed):
        (source / "MyAddon.lua").write_text("first")
        assert changed()
        # The caller is now building, and not consuming changes
        (source / "MyAddon.lua").write_text("second")
        time.sleep(0.3)
        assert changed()
        assert not changed()

    def test_config_edits_count_and_update_ignore_rules(self, source, changed):
        (source / ".pkgmeta").write_text("ignore: [MyAddon.lua]")
        assert changed()
        (source / "MyAddon.lua").write_text("now ignored")
        assert not changed()
        # An invalid edit still triggers a rebuild, but keeps the last good rules
        (source / ".pkgmeta").write_text("ignore: oops")
        assert changed()
        (source / "MyAddon.lua").write_text("still ignored")
        assert not changed()

    def test_reads_and_ignored_files_do_not_count(self, source, changed):
        (source / "MyAddon.lua").read_text()
        (source / "docs" / "guide.md").write_text("y")
        assert not changed()


# --- TOC names ---


class TestTocNames:
    @pytest.mark.parametrize(
        ("dir_name", "tocs", "expected"),
        [
            ("checkout", ["MyAddon"], "MyAddon"),
            ("checkout", ["MyAddon_Mainline", "MyAddon-Classic"], "MyAddon"),
            ("checkout", ["MyAddon_Options"], "MyAddon_Options"),
            ("checkout", ["_Classic"], "_Classic"),
            ("MyAddon_Classic", ["MyAddon_Classic"], "MyAddon_Classic"),
            ("MyAddon_Classic", ["MyAddon", "MyAddon_Classic"], "MyAddon"),
            ("MyAddon", ["MyAddon", "Other"], "MyAddon"),
            ("checkout", [], "checkout"),
        ],
    )
    def test_infer_package_name(self, dir_name, tocs, expected):
        paths = [Path(f"{name}.toc") for name in tocs]
        assert infer_package_name(paths, Path(dir_name)) == expected

    def test_ambiguous_names_rejected(self):
        with pytest.raises(ValueError, match=r"\(A, B\).*package-as"):
            infer_package_name([Path("A.toc"), Path("B.toc")], Path("checkout"))

    @pytest.mark.parametrize(
        ("toc", "expected"),
        [
            ("MyAddon", True),
            ("myaddon_mainline", True),
            ("MyAddon_Options", False),
            ("Other", False),
        ],
    )
    def test_has_matching_toc(self, tmp_path, toc, expected):
        make_addon(tmp_path / "MyAddon", {f"{toc}.toc": ""})
        assert has_matching_toc(tmp_path / "MyAddon") is expected


# --- AddonBuilder ---


class TestAddonBuilder:
    def test_copies_files_to_package_dir(self, tmp_path):
        source = tmp_path / "source"
        output = tmp_path / "output"
        make_addon(
            source,
            {
                "MyAddon.lua": "print('hello')",
                "MyAddon.toc": "## Title: MyAddon",
                ".pkgmeta": "package-as: MyAddon",
            },
        )

        builder = AddonBuilder(source, output)
        addon_dirs = builder.build()

        assert len(addon_dirs) == 1
        assert addon_dirs[0].name == "MyAddon"
        assert (addon_dirs[0] / "MyAddon.lua").read_text() == "print('hello')"
        assert (addon_dirs[0] / "MyAddon.toc").exists()

    def test_respects_gitignore(self, tmp_path):
        source = tmp_path / "source"
        output = tmp_path / "output"
        make_addon(
            source,
            {
                "MyAddon.lua": "print('hello')",
                ".gitignore": "*.bak\n",
                ".pkgmeta": "package-as: MyAddon",
                "backup.bak": "junk",
            },
        )

        builder = AddonBuilder(source, output)
        addon_dirs = builder.build()

        assert (addon_dirs[0] / "MyAddon.lua").exists()
        assert not (addon_dirs[0] / "backup.bak").exists()

    def test_merges_pkgmeta_ignore_with_gitignore(self, tmp_path):
        source = tmp_path / "source"
        output = tmp_path / "output"
        make_addon(
            source,
            {
                "MyAddon.lua": "print('hello')",
                ".gitignore": "*.bak\n",
                ".pkgmeta": "package-as: MyAddon\nignore:\n  - docs\n",
                "backup.bak": "junk",
                "docs/guide.md": "docs",
            },
        )

        builder = AddonBuilder(source, output)
        addon_dirs = builder.build()

        assert (addon_dirs[0] / "MyAddon.lua").exists()
        assert not (addon_dirs[0] / "backup.bak").exists()
        assert not (addon_dirs[0] / "docs").exists()

    def test_keyword_replacement_in_toc(self, tmp_path):
        source = tmp_path / "source"
        output = tmp_path / "output"
        make_addon(
            source,
            {
                "MyAddon.toc": "## Version: @project-version@",
                ".pkgmeta": "package-as: MyAddon",
            },
        )

        builder = AddonBuilder(source, output)
        addon_dirs = builder.build()

        content = (addon_dirs[0] / "MyAddon.toc").read_text()
        assert "@project-version@" not in content
        assert "## Version:" in content

    @pytest.mark.parametrize("pkgmeta", [None, "ignore: [Dev.toc]"])
    def test_package_named_after_toc(self, tmp_path, capsys, pkgmeta):
        source = make_addon(tmp_path / "checkout", {"MyAddon.toc": "x"})
        if pkgmeta:
            make_addon(source, {".pkgmeta": pkgmeta, "Dev.toc": "x"})
        addon_dirs = AddonBuilder(source, tmp_path / "output").build()
        assert [d.name for d in addon_dirs] == ["MyAddon"]
        assert capsys.readouterr().err == ""

    def test_warns_about_folder_without_matching_toc(self, tmp_path, capsys):
        source = make_addon(
            tmp_path / "source",
            {"MyAddon.toc": "x", ".pkgmeta": "package-as: MyAdon"},
        )
        AddonBuilder(source, tmp_path / "output").build()
        assert "MyAdon won't load in game" in capsys.readouterr().err

    def test_no_pkgmeta_uses_dirname(self, tmp_path):
        source = tmp_path / "MyAddon"
        output = tmp_path / "output"
        make_addon(
            source,
            {
                "MyAddon.lua": "print('hello')",
            },
        )

        builder = AddonBuilder(source, output)
        addon_dirs = builder.build()

        assert len(addon_dirs) == 1
        assert addon_dirs[0].name == "MyAddon"

    def test_move_folders(self, tmp_path):
        source = tmp_path / "source"
        output = tmp_path / "output"
        make_addon(
            source,
            {
                "Core.lua": "-- core",
                "Options/Options.lua": "-- options",
                ".pkgmeta": """
package-as: MyAddon
move-folders:
  MyAddon/Options: MyAddon_Options
""",
            },
        )

        builder = AddonBuilder(source, output)
        addon_dirs = builder.build()

        names = sorted(d.name for d in addon_dirs)
        assert "MyAddon_Options" in names
        assert (output / "MyAddon_Options" / "Options.lua").read_text() == "-- options"

    @pytest.mark.parametrize(
        ("leftover", "expected"),
        [
            ("MyAddon.toc", ["MyAddon", "MyAddon_Options"]),
            ("README.md", ["MyAddon_Options"]),
        ],
    )
    def test_move_folders_keeps_main_addon(self, tmp_path, leftover, expected):
        source = make_addon(
            tmp_path / "source",
            {
                leftover: "x",
                "Options/Options.toc": "x",
                ".pkgmeta": "package-as: MyAddon\n"
                "move-folders:\n  MyAddon/Options: MyAddon_Options\n",
            },
        )
        addon_dirs = AddonBuilder(source, tmp_path / "output").build()
        assert [d.name for d in addon_dirs] == expected

    def test_move_folders_onto_package_name(self, tmp_path):
        source = make_addon(
            tmp_path / "source",
            {
                "README.md": "x",
                "MyAddon/MyAddon.toc": "x",
                ".pkgmeta": "package-as: MyAddon\n"
                "move-folders:\n  MyAddon/MyAddon: MyAddon\n",
            },
        )
        addon_dirs = AddonBuilder(source, tmp_path / "output").build()
        assert [d.name for d in addon_dirs] == ["MyAddon"]
        assert [f.name for f in addon_dirs[0].iterdir()] == ["MyAddon.toc"]

    def test_hidden_files_excluded(self, tmp_path):
        source = tmp_path / "source"
        output = tmp_path / "output"
        make_addon(
            source,
            {
                "MyAddon.lua": "print('hello')",
                ".pkgmeta": "package-as: MyAddon",
                ".secret": "password123",
            },
        )

        builder = AddonBuilder(source, output)
        addon_dirs = builder.build()

        assert not (addon_dirs[0] / ".secret").exists()
        assert not (addon_dirs[0] / ".pkgmeta").exists()

    def test_toc_bom_handling(self, tmp_path):
        source = tmp_path / "source"
        output = tmp_path / "output"
        source.mkdir(parents=True)
        (source / ".pkgmeta").write_text("package-as: MyAddon")
        # Write TOC with BOM
        toc_content = "\ufeff## Version: @project-version@\n"
        (source / "MyAddon.toc").write_bytes(toc_content.encode("utf-8-sig"))

        builder = AddonBuilder(source, output)
        addon_dirs = builder.build()

        content = (addon_dirs[0] / "MyAddon.toc").read_text()
        assert "@project-version@" not in content


# --- Target Directory Resolution ---


@pytest.fixture
def target_map(tmp_path):
    return load_target_map(tmp_path / "no-config.toml")


class TestTargetDirs:
    def test_finds_existing_dirs(self, tmp_path, target_map):
        retail = tmp_path / "_retail_" / "Interface" / "AddOns"
        retail.mkdir(parents=True)
        classic = tmp_path / "_classic_" / "Interface" / "AddOns"
        classic.mkdir(parents=True)

        result = get_target_dirs(tmp_path, ["mainline"], ["live"], target_map)
        assert retail in result

    def test_skips_missing_dirs(self, tmp_path, target_map):
        # No directories created
        result = get_target_dirs(tmp_path, ["mainline"], ["live"], target_map)
        assert result == []

    def test_classic_live_includes_all_variants(self, tmp_path, target_map):
        for name in ["classic", "classic_era", "anniversary", "forever"]:
            (tmp_path / f"_{name}_" / "Interface" / "AddOns").mkdir(parents=True)

        result = get_target_dirs(tmp_path, ["classic"], ["live"], target_map)
        assert len(result) == 4

    def test_multiple_flavors_and_channels(self, tmp_path, target_map):
        for name in ["retail", "ptr"]:
            (tmp_path / f"_{name}_" / "Interface" / "AddOns").mkdir(parents=True)

        result = get_target_dirs(tmp_path, ["mainline"], ["live", "ptr"], target_map)
        assert len(result) >= 2


class TestTargetConfig:
    def test_bundled_defaults(self, target_map):
        assert target_map["mainline"]["live"] == ["retail"]
        assert "forever" in target_map["classic"]["live"]
        assert "forever_ptr" in target_map["classic"]["ptr"]

    def test_user_config_replaces_only_listed_channels(self, tmp_path, target_map):
        config = tmp_path / "config.toml"
        config.write_text(
            '[targets.classic]\nlive = ["forever"]\nptr = []\n'
            '[targets.custom]\nlive = ["mine"]\n'
        )
        assert load_target_map(config) == {
            "mainline": target_map["mainline"],
            "classic": target_map["classic"] | {"live": ["forever"], "ptr": []},
            "custom": {"live": ["mine"]},
        }

    def test_empty_config_uses_defaults(self, tmp_path, target_map):
        config = tmp_path / "config.toml"
        config.write_text("")
        assert load_target_map(config) == target_map

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            ('[targets]\nclassic = ["forever"]', "must be a list of names"),
            ('[targets.classic]\nlive = "forever"', "must be a list of names"),
            ("[targets.classic]\nlive = [1]", "must be a list of names"),
            ('[classic]\nlive = ["forever"]', "unknown setting: classic"),
            ("[targets", "config.toml: "),
        ],
    )
    def test_invalid_config(self, tmp_path, content, message):
        config = tmp_path / "config.toml"
        config.write_text(content)
        with pytest.raises(ValueError, match=message):
            load_target_map(config)

    def test_legacy_yaml_config_rejected_until_migrated(self, tmp_path):
        (tmp_path / "targets.yaml").write_text("classic:\n  live: [forever]\n")
        config = tmp_path / "config.toml"
        with pytest.raises(ValueError, match="no longer supported"):
            load_target_map(config)

        config.write_text('[targets.classic]\nlive = ["forever"]\n')
        assert load_target_map(config)["classic"]["live"] == ["forever"]


# --- Argument Parsing ---


class TestParseArgs:
    @pytest.fixture
    def parse(self, monkeypatch, target_map):
        def _parse(*argv):
            monkeypatch.setattr("sys.argv", ["wowp", *argv])
            return parse_args(target_map)

        return _parse

    def test_defaults(self, parse):
        args = parse()
        assert args.flavor == ["mainline", "classic"]
        assert args.channel == ["live"]

    def test_shorthand_flags(self, parse):
        args = parse("--retail", "--mainline", "--ptr", "--beta")
        assert args.flavor == ["mainline"]
        assert args.channel == ["ptr", "beta"]


# --- Main ---


class TestMain:
    @pytest.mark.parametrize(
        ("filename", "exit_code"),
        [("MyAddon.toc", 0), (".pkgmeta", 0), ("notes.txt", 1)],
    )
    def test_requires_addon_dir(
        self, tmp_path, monkeypatch, capsys, filename, exit_code
    ):
        source = make_addon(tmp_path / "MyAddon", {filename: ""})
        addons = tmp_path / "wow" / "_retail_" / "Interface" / "AddOns"
        addons.mkdir(parents=True)
        monkeypatch.chdir(source)
        monkeypatch.setenv("WOW_HOME", str(tmp_path / "wow"))
        monkeypatch.setattr("sys.argv", ["wowp"])
        monkeypatch.setattr(
            "wowp.cli.load_target_map", lambda: {"mainline": {"live": ["retail"]}}
        )

        assert main() == exit_code
        assert (addons / "MyAddon").exists() == (exit_code == 0)
        if exit_code:
            assert "No .pkgmeta or .toc" in capsys.readouterr().err
