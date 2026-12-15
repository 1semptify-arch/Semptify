"""Canonical vault folder creation resolver.

Any service writing into a lazy-declared folder calls ensure before the
write; the folder materializes the first time it's actually needed instead
of at provisioning time. Provider create_folder() is idempotent — an
existing folder is a no-op, so callers never check first (one API call,
not two).

Dependency envelope matches db.py: stdlib + vault_paths/path_utils. No FastAPI,
SQLAlchemy, or navigation.
"""

from __future__ import annotations

import logging

from app.core.path_utils import normalize_cloud_path

logger = logging.getLogger(__name__)


def folder_creation_chain(path: str) -> list[str]:
    """Return every path segment in parent-before-child creation order.

    Dropbox in particular cannot create a deep leaf when its parent is absent,
    despite the provider interface documenting parent creation. The canonical
    resolver therefore never asks a provider for a deep path directly.
    """
    normalized = normalize_cloud_path(path)
    if not normalized:
        raise ValueError("vault folder path cannot be empty")
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"invalid vault folder path: {path!r}")
    return ["/".join(parts[: index + 1]) for index in range(len(parts))]


async def ensure_folder_path(storage, path: str, ensured: set[str] | None = None) -> bool:
    """Ensure one cloud folder path exists, parent-before-child.

    Returns False when the provider explicitly refuses a segment. Provider
    exceptions propagate so service callers keep their existing failure
    semantics; batch callers catch and convert them as appropriate.
    """
    chain = folder_creation_chain(path)
    ensured = ensured if ensured is not None else set()
    for segment_path in chain:
        if segment_path in ensured:
            continue
        created = await storage.create_folder(segment_path)
        if not created:
            logger.error("create_folder returned False for %s", segment_path)
            return False
        ensured.add(segment_path)
    return True


async def ensure_vault_folders(storage, paths: list[str]) -> bool:
    """Create each path (and parents) if missing. Returns False on first
    failure — a False means the following write will fail too, so callers
    should surface it rather than continue.
    """
    ensured: set[str] = set()
    for path in paths:
        try:
            created = await ensure_folder_path(storage, path, ensured)
        except Exception as exc:  # provider adapters return False or raise
            logger.error("First-use folder creation failed for %s: %s", path, exc)
            return False
        if not created:
            # ensure_folder_path logs the exact segment that refused; surface
            # the requested leaf here so callers know which write is blocked.
            logger.error("folder creation chain failed for %s", path)
            return False
    return True


async def ensure_parent_for_file(storage, file_path: str) -> bool:
    """Ensure the parent folder of a file path exists before writing it."""
    parent = file_path.rsplit("/", 1)[0] if "/" in file_path else file_path
    return await ensure_vault_folders(storage, [parent])
