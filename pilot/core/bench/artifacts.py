from __future__ import annotations

import logging
import os
import re
import shutil
import sys
from pathlib import Path

from pilot.exceptions import BenchError, CommandError
from pilot.internal.atomic_file import exclusive_file_lock
from pilot.internal.command import run_command

# GNU cp's report of a source entry that was listed, then deleted before it was read.
VANISHED_FILE = re.compile(
    r"cp: cannot (?:stat|open|access) '(?P<path>.+)'(?: for reading)?: No such file or directory"
)


class BenchArtifacts:
    """Copy prepared dependencies and assets, relocating links to their new owner."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def restore(self, bench, paths: list[str]) -> None:
        """Copy the saved paths into the bench and repoint links that pointed at the saved copy."""
        for path in paths:
            self.copy_directory(self.root / path, bench.path / path)
            self.relocate_links(self.root, bench.path.resolve(), root=bench.path / path)

    @staticmethod
    def copy_directory(source: Path, destination: Path) -> None:
        """Copy a directory tree; refuse a symlinked destination."""
        if destination.is_symlink():
            raise BenchError(f"Refusing to copy into a symlinked directory: {destination}")
        destination.mkdir(parents=True, exist_ok=True)
        argv = ["cp", "-a"]
        if sys.platform == "linux":
            argv.append("--reflink=auto")
        elif sys.platform == "darwin":
            try:
                run_command([*argv, "-c", str(source) + "/.", str(destination)])
                return
            except CommandError:
                pass  # clonefile is unavailable across volumes or on non-APFS storage.
        try:
            run_command([*argv, str(source) + "/.", str(destination)], env={**os.environ, "LC_ALL": "C"})
        except CommandError as error:
            vanished = BenchArtifacts.get_vanished_paths(source, error.message)
            if not vanished:
                raise
            logging.warning(
                "Skipped %d file(s) deleted during the copy: %s", len(vanished), ", ".join(vanished)
            )

    @staticmethod
    def get_vanished_paths(source: Path, failure: str) -> list[str]:
        """Source paths cp skipped because they were deleted mid-copy; empty if anything else failed."""
        details = [line for line in failure.splitlines()[1:] if line]
        matches = [VANISHED_FILE.fullmatch(line) for line in details]
        paths = [os.path.normpath(match["path"]) for match in matches if match]
        if not details or len(paths) != len(details):
            return []
        root = source.resolve()
        if any(os.path.lexists(path) or not Path(path).resolve().is_relative_to(root) for path in paths):
            return []
        return paths

    @staticmethod
    def prune(root: Path, keep: int, marker: str) -> None:
        """Delete all but the `keep` most recently used entries; `marker` goes first to invalidate."""
        entries = []
        for path in root.iterdir():
            if re.fullmatch(r"[0-9a-f]{64}", path.name):
                try:
                    entries.append((path.stat().st_mtime, path))
                except FileNotFoundError:
                    continue
        for _mtime, entry in sorted(entries, reverse=True)[keep:]:
            with exclusive_file_lock(root / f"{entry.name}.guard"):
                if not entry.is_dir():
                    continue
                (entry / marker).unlink(missing_ok=True)
                shutil.rmtree(entry)

    @staticmethod
    def relocate_links(source: Path, destination: Path, *, root: Path | None = None) -> None:
        """Rewrite absolute links under root that point into source so they point into destination."""
        directories = [root or destination]
        while directories:
            with os.scandir(directories.pop()) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        target = Path(os.readlink(entry.path))
                        if target.is_absolute() and target.is_relative_to(source):
                            path = Path(entry.path)
                            path.unlink()
                            path.symlink_to(destination / target.relative_to(source))
                    elif entry.is_dir(follow_symlinks=False):
                        directories.append(Path(entry.path))
