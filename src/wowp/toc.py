"""Addon names from TOC file names."""

import re
from pathlib import Path

# Suffixes the game uses to pick a TOC file for a game type or family, plus
# older ones. See https://warcraft.wiki.gg/wiki/TOC_format#Naming
_GAME_SUFFIX = re.compile(
    r"(?<=.)[-_](?:Mainline|Classic"
    r"|Standard|Forever|Camelot|Mists|Cata|Wrath|TBC|Vanilla"
    r"|Plunderstorm|WoWLabs|WoWHack"
    r"|BCC|WOTLKC?)$",
    re.IGNORECASE,
)


def _strip_game_suffix(name: str) -> str:
    """MyAddon_Mainline -> MyAddon, but MyAddon_Options is unchanged."""
    return _GAME_SUFFIX.sub("", name)


def infer_package_name(tocs: list[Path], source_dir: Path) -> str:
    """
    Name a package after its top-level TOC files.

    Falls back to the directory name if there are none. The directory name also
    settles which TOC is the main one when they have different names.
    """
    dir_name = source_dir.name
    stems = {toc.stem for toc in tocs}

    # An addon can itself be called e.g. MyAddon_Classic
    if not stems or stems == {dir_name}:
        return dir_name

    names = {_strip_game_suffix(stem) for stem in stems}
    if len(names) == 1:
        return names.pop()
    if dir_name in names:
        return dir_name
    raise ValueError(
        f"Can't tell the addon's name from its TOC files ({', '.join(sorted(names))}). "
        f"Set 'package-as' in .pkgmeta."
    )


def has_matching_toc(addon_dir: Path) -> bool:
    """Check for a TOC named after its folder, without which the game skips it."""
    name = addon_dir.name.lower()
    return any(
        name in (toc.stem.lower(), _strip_game_suffix(toc.stem).lower())
        for toc in addon_dir.glob("*.toc")
    )
