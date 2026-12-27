# AGENTS.md

## Project Overview

wowp is a fast World of Warcraft addon builder and deployer for local development. It's a Python package (`src/wowp/`) that:
- Parses `.pkgmeta` files (YAML format used by WoW addon developers)
- Manages external dependencies from Git and SVN repositories
- Builds and deploys addons to multiple WoW installations (retail, classic, PTR, beta)
- Provides watch mode for automatic rebuilds on file changes

## Development Commands

### Setup
```bash
python3 -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

### Running the tool
```bash
# Basic build and deploy (from an addon directory with .pkgmeta)
wowp

# Watch mode for development
wowp --watch

# Deploy to specific flavors/channels
wowp --retail --ptr

# Without the console script
python -m wowp

# Cache management
wowp --cache-info
wowp --refresh-externals
wowp --clear-cache
```

### Tests, lint, format
```bash
pytest
ruff check
ruff format
```

## Architecture

### Modules (src/wowp/)

| Module | Responsibility |
| --- | --- |
| `cli.py` | Argument parsing, cache commands, `main()` |
| `targets.py` | Load targets and user config, resolve client directories |
| `watch.py` | Watch mode |
| `deploy.py` | `build_and_deploy()`: build to a temp dir, copy into clients |
| `builder.py` | `AddonBuilder`: assemble a package |
| `fetcher.py` | `ExternalFetcher` and SVN URL helpers |
| `cache.py` | `ExternalsCache` |
| `ignore.py` | `IgnoreMatcher` |
| `pkgmeta.py` | `.pkgmeta` data model and parser |
| `toc.py` | Package name from TOC file names, folder/TOC name check |
| `console.py` | Colors and status lines |

`cli` sits at the top; `pkgmeta`, `toc` and `console` import nothing from the package.

### Core Components

**PkgMeta & External parsing**
- `parse_pkgmeta()` reads `.pkgmeta` YAML files
- `External` dataclass represents a single external dependency (Git/SVN)
- Supports both simple URL format and expanded format with tags/branches/commits
- `_detect_vcs_type()` auto-detects Git vs SVN from URL patterns; other types (`zip`, `hg`) are rejected
- A folder after the repository in a Git URL (`x.git/Folder`) is moved to `path`
- `path` selects a folder of the external; `tag: latest` means the newest tag, or the unpinned version if there are none (as in the BigWigs packager)
- Parsing rejects folders outside the package and refs/URLs starting with `-`, since a `.pkgmeta` may come from someone else and wowp replaces the folders it names

**ExternalsCache**
- Caches external dependencies at `~/.cache/wowp/externals/`
- Uses SHA256 hash of URL + destination name as cache key
- Tagged/commit-pinned externals cached forever; trunk/branch/`tag: latest` expire after 24h
- Stores metadata in `.wowp_meta.json` alongside cached content

**ExternalFetcher**
- Fetches dependencies from Git and SVN with retry logic
- **Key optimization**: `group_externals()` batches unpinned SVN trunk externals by base URL to fetch the parent repo once; `fetch_batch()` fetches each batch
- Uses shallow clones for Git when possible
- Retries failures with exponential backoff, except those matching `_PERMANENT_ERROR` (wrong URL/ref, denied access)
- Removes `.git` and `.svn` directories after checkout to save space

**IgnoreMatcher**
- Gitignore-style pattern matcher for filtering files during build
- Supports glob patterns: `*`, `**`, `?`, `[...]`, negation (`!`), directory-only (`/`), backslash escapes
- Hand-written on purpose: in a fuzz comparison with git, pathspec 1.1.1 disagreed on some `**` and re-inclusion patterns where this did not
- Always ignores hidden files (starting with `.`)
- `build_ignore_matcher()` combines `.gitignore` patterns with the `.pkgmeta` ignore list
- Files inside an ignored directory are ignored (as in git); the build walk prunes ignored directories

**Ignore rules for externals**
- `packager_ignore()` follows the BigWigs packager instead of gitignore: patterns are anchored to the package root and `*` includes slashes
- An external's own `.pkgmeta` ignore list and hidden files are left out when caching it; the addon's ignore list is applied when copying from the cache, so editing it needs no refetch
- The addon's `.gitignore` is not applied to externals, since it often lists `Libs/`
- Increase `CACHE_FORMAT` when changing what is cached

**AddonBuilder**
- Main build orchestrator using temporary staging directory
- Build process:
  1. Parse `.pkgmeta` to get package name (default: from the TOC file names), externals, move-folders, ignore patterns
  2. Fetch all externals to staging directory
  3. Copy addon source files (respecting ignore patterns)
  4. Apply `move-folders` mappings for multi-addon packages
  5. Replace `@project-version@` keyword in `.toc` files with git describe output
  6. Warn about addon folders without a matching TOC, which the game won't load
- Returns list of addon directories ready for deployment

**Watch mode**
- `watch_changes()` wraps the watchfiles library, which debounces changes and keeps those made during a build
- Respects ignore patterns to avoid triggering on cache/build files; editing `.pkgmeta` or `.gitignore` reloads them and rebuilds
- Rebuilds automatically on changes, shows timestamp for each rebuild

**Deployment**
- Target directories mapped by flavor (mainline/classic) and channel (live/ptr/beta/alpha)
- Defaults live in `src/wowp/targets.toml` (bundled); `load_target_map()` overlays `[targets.<flavor>]` channels from `~/.config/wowp/config.toml`
- `--flavor`/`--channel` choices and `--<flavor>`/`--<channel>` shorthand flags are derived from the loaded config (`--retail` aliases `mainline`)
- WoW addon directories have format: `WOW_HOME/_<target>_/Interface/AddOns`
- Example targets: `retail`, `ptr`, `classic`, `classic_era`, `anniversary`, `forever`, `classic_ptr`, etc.
- Deploys all addons from build to all matching target directories

## Important Patterns

### Move-folders behavior
When `.pkgmeta` has `move-folders`, the source files go into a package subdirectory first, then move-folders paths are relative to the staging root. This allows creating multi-addon packages from a single repository. Whatever remains in the package directory is deployed too if it has a top-level `.toc`.

### SVN optimization for WowAce/CurseForge
Many WoW addon libraries are hosted on repos.wowace.com or repos.curseforge.com. When multiple externals come from the same base SVN URL (e.g., `https://repos.wowace.com/wow/libstub/trunk/`), the fetcher checks out the parent once and copies subdirectories to save bandwidth. Externals with a tag, branch, or commit are never grouped, since the shared checkout is always trunk HEAD.

### Git version detection
`get_project_version()` uses `git describe --tags --always --abbrev=7` to generate version strings, which gets replaced in TOC files during build.

## Environment Requirements

- **WOW_HOME**: Must be set to WoW installation directory for deployment
- Python 3.11+
- Git and SVN executables in PATH (for external dependencies)
- Dependencies: pyyaml>=6.0, watchfiles>=1.0

## Testing wowp

To test wowp, you need:
1. A WoW addon directory with `.pkgmeta` file
2. WOW_HOME environment variable pointing to WoW installation
3. At least one WoW flavor installed (retail or classic)

The tool is designed to be run from within an addon's source directory.
