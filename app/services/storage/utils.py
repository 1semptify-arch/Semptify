import logging

from app.services.storage.base import canonical_file_id_reference

logger = logging.getLogger(__name__)


async def download_prefer_id(storage, storage_path: str, provider_file_id: str | None = None):
    """Try a provider-native id download when supported, otherwise download by path."""
    if provider_file_id and getattr(storage, "supports_file_id_download", False):
        id_reference = canonical_file_id_reference(provider_file_id)
        if id_reference:
            try:
                return await storage.download_file(id_reference)
            except Exception as exc:
                logger.debug("ID-based download failed for %s, falling back to path: %s", provider_file_id, exc)
    return await storage.download_file(storage_path)
