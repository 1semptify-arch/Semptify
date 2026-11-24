"""Mock storage provider — in-memory stand-in for the Drive/Dropbox API.

Mirrors the contract the real providers implement in
app/services/storage/base.py: folders exist by path, files exist inside
folders. Nothing leaves memory.
"""

from __future__ import annotations


class MockProvider:
    def __init__(self):
        # path -> set of file names inside that folder
        self._folders: dict[str, set[str]] = {}
        self.calls: list[tuple[str, str]] = []  # audit log of provider ops

    def create_folder(self, path: str) -> bool:
        """Find-or-create semantics, like the real create_folder()."""
        self.calls.append(("create_folder", path))
        if path in self._folders:
            return True
        self._folders[path] = set()
        return True

    def folder_exists(self, path: str) -> bool:
        return path in self._folders

    def upload_file(self, folder_path: str, name: str, content: str) -> bool:
        self.calls.append(("upload_file", f"{folder_path}/{name}"))
        if folder_path not in self._folders:
            raise RuntimeError(f"parent folder missing: {folder_path}")
        self._folders[folder_path].add(name)
        return True

    def file_exists(self, folder_path: str, name: str) -> bool:
        return name in self._folders.get(folder_path, set())

    def list_folders(self) -> list[str]:
        return sorted(self._folders)
