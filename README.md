# wowp

A fast World of Warcraft addon builder and deployer for local development.
This iteration was mostly vibe coded, but works OK for my purposes.

## Features

- Parses `.pkgmeta` files
- Caches external dependencies for fast rebuilds
- Supports Git and SVN externals
- Deploys to multiple WoW clients (retail, classic, anniversary, forever, PTR, beta)
- **Watch mode** - automatically rebuilds on file changes
- Colored terminal output with progress indicators

## Installation

```bash
git clone https://github.com/Tuller/wowp.git
cd wowp
pipx install .
```

### Development

```bash
python3 -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -e ".[dev]"

pytest                       # Run tests
ruff check && ruff format    # Lint and format
```

See [AGENTS.md](AGENTS.md) for the module layout and design notes.

## Requirements

- Python 3.11+
- Git (for Git externals; private repositories need SSH or a credential helper, since
  wowp won't prompt for a login)
- SVN (for SVN externals)
- `WOW_HOME` environment variable set to your WoW installation directory

## Usage

Run from your addon's directory, which must contain a `.pkgmeta` or `.toc` file:

```bash
# Build and deploy to all flavors (retail + classic), live channel
wowp

# Watch mode - rebuild on file changes
wowp --watch               # or -w

# Deploy to specific flavors/channels
wowp --retail              # Retail only
wowp --classic             # Classic only
wowp --retail --ptr        # Retail PTR
wowp --classic --beta      # Classic Beta

# Combine watch with flavor/channel selection
wowp --watch --retail      # Watch and deploy to retail only

# Cache management
wowp --cache-info          # Show cache statistics
wowp --refresh-externals   # Force re-download all externals
wowp --clear-cache         # Clear the cache
```

## Target Configuration

Flavors, channels, and the client directories they deploy to are defined in
[`src/wowp/targets.toml`](src/wowp/targets.toml). Each name maps to
`$WOW_HOME/_<name>_/Interface/AddOns`; directories that don't exist are skipped.

To customize, create `~/.config/wowp/config.toml` (or `$XDG_CONFIG_HOME/wowp/config.toml`)
with just the channels you want to change:

```toml
[targets.classic]
live = ["classic_era"]  # replaces the default classic/live list
ptr = []                # never deploy to classic PTR clients
```

Everything you don't list keeps its default. You can also add new flavors and channels: the
`--flavor`/`--channel` choices and the `--<flavor>`/`--<channel>` shorthand flags are generated
from the combined result.

Older versions read `~/.config/wowp/targets.yaml` instead, which replaced the defaults entirely.
If you have one, move your changes to `config.toml` and delete it.

## Supported .pkgmeta Features

- `package-as` - Package name. Defaults to the name of your `.toc` file, without game suffixes
  such as `_Mainline`
- `externals` - Git/SVN dependencies (simple and expanded format, with `tag`, `branch`, `commit`,
  `type` and `path`). `tag: latest` uses the newest tag. A Git URL can end with a folder, as in
  `https://github.com/user/repo.git/Folder`. Zip and Mercurial externals are not supported
- `move-folders` - Directory restructuring for multi-addon packages
- `ignore` - File patterns to exclude. For your own files these work as in `.gitignore`. For files from
  externals they work as in the BigWigs packager: a pattern starts at the top of the package, as in
  `Libs/LibStub/tests`. An external's own `.pkgmeta` ignore list is followed too
- `@project-version@` keyword replacement in TOC files

## Caching

External dependencies are cached at `~/.cache/wowp/externals/`:

- Tagged or commit-pinned externals are cached forever
- Trunk/branch/`tag: latest` externals expire after 24 hours
- SVN repositories from the same base URL are fetched once and shared
