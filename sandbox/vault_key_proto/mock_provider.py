"""Mock storage provider for the vault-key prototype — content-faithful.

Unlike vault_lazy_proto's name-only mock, this one stores real file bytes:
the crypto model lives or dies on content round-trips. Also carries fault
injection hooks so the stress suite can simulate provider failures,
truncated writes, and bit corruption — the real-world hiccups.

Nothing leaves memory.
"""

from __future__ import annotations


class MockProvider:
    def __init__(self):
        # folder_path -> {filename: bytes}
        self._folders: dict[str, dict[str, bytes]] = {}
        self.calls: list[tuple[str, str]] = []  # audit log of provider ops
        # fault injection
        self.fail_next_writes: int = 0        # next N uploads raise
        self.truncate_next_write: bool = False  # next upload silently truncates
        self.offline: bool = False            # everything raises
        # Targeted fault injection — lets a test hit vault.config specifically
        # rather than whichever write happens to be first.
        self.fail_path_fragment: str | None = None
        self.fail_fragment_writes: int = 0
        self.truncate_path_fragment: str | None = None

    # -- internal helpers -------------------------------------------------
    def _gate(self):
        if self.offline:
            raise ConnectionError("provider offline (injected)")

    # -- provider contract ------------------------------------------------
    def create_folder(self, path: str) -> bool:
        self._gate()
        self.calls.append(("create_folder", path))
        if path not in self._folders:
            self._folders[path] = {}
        return True

    def folder_exists(self, path: str) -> bool:
        return path in self._folders

    def upload_file(self, folder_path: str, name: str, content: bytes) -> bool:
        self._gate()
        self.calls.append(("upload_file", f"{folder_path}/{name}"))
        path = f"{folder_path}/{name}"
        if self.fail_next_writes > 0:
            self.fail_next_writes -= 1
            raise ConnectionError("write failed (injected)")
        if (
            self.fail_path_fragment
            and self.fail_path_fragment in path
            and self.fail_fragment_writes > 0
        ):
            self.fail_fragment_writes -= 1
            raise ConnectionError("targeted write failed (injected)")
        if folder_path not in self._folders:
            raise RuntimeError(f"parent folder missing: {folder_path}")
        truncate = self.truncate_next_write or (
            self.truncate_path_fragment and self.truncate_path_fragment in path
        )
        if truncate:
            self.truncate_next_write = False
            self.truncate_path_fragment = None
            content = content[: max(1, len(content) // 2)]  # silent truncation
        self._folders[folder_path][name] = bytes(content)
        return True

    def download_file(self, folder_path: str, name: str) -> bytes:
        self._gate()
        self.calls.append(("download_file", f"{folder_path}/{name}"))
        try:
            return self._folders[folder_path][name]
        except KeyError:
            raise FileNotFoundError(f"{folder_path}/{name}")

    def file_exists(self, folder_path: str, name: str) -> bool:
        return name in self._folders.get(folder_path, {})

    def list_files(self, folder_path: str) -> list[str]:
        return sorted(self._folders.get(folder_path, {}))

    def list_folders(self) -> list[str]:
        return sorted(self._folders)

    # -- test forensics helpers -------------------------------------------
    def corrupt_file(self, folder_path: str, name: str, byte_index: int = 0):
        """Flip one byte in a stored file — simulates storage corruption/tamper."""
        data = bytearray(self._folders[folder_path][name])
        data[byte_index] ^= 0xFF
        self._folders[folder_path][name] = bytes(data)

    def delete_file(self, folder_path: str, name: str):
        del self._folders[folder_path][name]

    def raw_bytes(self, folder_path: str, name: str) -> bytes:
        return self._folders[folder_path][name]

    def all_content_bytes(self) -> bytes:
        """Every byte stored anywhere — for the no-plaintext-at-rest proof."""
        out = bytearray()
        for folder in self._folders.values():
            for content in folder.values():
                out.extend(content)
        return bytes(out)
