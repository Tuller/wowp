"""Building an addon and copying it into WoW clients."""

import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml

from wowp.builder import AddonBuilder
from wowp.console import checkmark, print_error, status


def deploy_addons(addon_dirs: list[Path], target_dirs: list[Path]) -> None:
    """Deploys addons to the target directories."""
    addon_names = ", ".join(d.name for d in addon_dirs)
    status("Deploying", f"{addon_names} to {len(target_dirs)} targets", flush=True)

    for target_dir in target_dirs:
        target_name = target_dir.parent.parent.name.strip("_")
        print(f"{'':>13}{target_name}", end=" ", flush=True)

        for addon_dir in addon_dirs:
            dest_addon_dir = target_dir / addon_dir.name
            if dest_addon_dir.exists():
                shutil.rmtree(dest_addon_dir)
            shutil.copytree(addon_dir, dest_addon_dir)

        print(checkmark())


def build_and_deploy(
    source_dir: Path, target_dirs: list[Path], force_refresh: bool = False
) -> bool:
    """Build and deploy addon. Returns True on success."""
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            builder = AddonBuilder(
                source_dir=source_dir,
                output_dir=Path(temp_dir),
                force_refresh=force_refresh,
            )
            addon_dirs = builder.build()
            deploy_addons(addon_dirs, target_dirs)
        return True
    except (
        RuntimeError,
        ValueError,
        OSError,
        yaml.YAMLError,
        subprocess.CalledProcessError,
    ) as e:
        print_error(str(e))
        return False
