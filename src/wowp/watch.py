"""Watch mode: rebuild when source files change."""

import threading
import time
from pathlib import Path

import yaml
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from wowp.console import print_error, status
from wowp.deploy import build_and_deploy
from wowp.ignore import IgnoreMatcher, build_ignore_matcher
from wowp.pkgmeta import load_pkgmeta


class AddonChangeHandler(FileSystemEventHandler):
    """Handles file system events and triggers rebuilds with debouncing."""

    DEBOUNCE_SECONDS = 1.0

    def __init__(self, source_dir: Path, ignore_matcher: IgnoreMatcher):
        super().__init__()
        self.source_dir = source_dir
        self.ignore_matcher = ignore_matcher
        self.last_change_time: float | None = None
        self.pending_rebuild = False
        self._lock = threading.Lock()

    def _should_ignore(self, path: str) -> bool:
        """Check if path should be ignored."""
        return self.ignore_matcher.is_ignored(Path(path))

    def on_any_event(self, event):
        """Handle any file system event."""
        # Ignore directory events
        if event.is_directory:
            return

        # Check if path should be ignored
        if self._should_ignore(event.src_path):
            return

        # Also check dest_path for move events
        dest_path = getattr(event, "dest_path", None)
        if dest_path and self._should_ignore(dest_path):
            return

        with self._lock:
            self.last_change_time = time.time()
            self.pending_rebuild = True

    def should_rebuild(self) -> bool:
        """Check if enough time has passed since last change to trigger rebuild."""
        with self._lock:
            if not self.pending_rebuild:
                return False

            if self.last_change_time is None:
                return False

            elapsed = time.time() - self.last_change_time
            if elapsed >= self.DEBOUNCE_SECONDS:
                self.pending_rebuild = False
                return True

            return False

    def reset(self):
        """Reset the handler state after a rebuild."""
        with self._lock:
            self.pending_rebuild = False
            self.last_change_time = None


def watch_and_build(
    source_dir: Path, target_dirs: list[Path], force_refresh: bool = False
) -> int:
    """Watch for changes and rebuild automatically."""
    try:
        ignore_matcher = build_ignore_matcher(source_dir, load_pkgmeta(source_dir))
    except (ValueError, OSError, yaml.YAMLError) as e:
        print_error(f"Failed to load .pkgmeta: {e}")
        return 1

    # Initial build
    if not build_and_deploy(source_dir, target_dirs, force_refresh):
        print_error("Initial build failed. Watching for changes...")

    # Set up file watcher
    event_handler = AddonChangeHandler(source_dir, ignore_matcher)
    observer = Observer()
    observer.schedule(event_handler, str(source_dir), recursive=True)
    observer.start()

    status("Watching", "for changes... (Ctrl+C to stop)")

    try:
        while True:
            time.sleep(0.1)  # Check every 100ms

            if event_handler.should_rebuild():
                print()
                build_and_deploy(source_dir, target_dirs, force_refresh=False)
                event_handler.reset()
                status("Watching", "for changes... (Ctrl+C to stop)")

    except KeyboardInterrupt:
        print()
        status("Stopped", "")
        observer.stop()

    observer.join()
    return 0
