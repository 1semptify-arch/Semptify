"""
Legacy Export/Import Module Manifest

Quarantined compatibility shell for the retired server-side artifact surface.
"""

import logging

from app.sdk import ModuleCapability, ModuleManifest, ProductTier

logger = logging.getLogger(__name__)


MANIFEST = ModuleManifest(
    name="export_import",
    display_name="Legacy Export/Import (Quarantined)",
    description="Quarantined legacy export/import endpoints; canonical document export is /api/vault/export",
    version="1.0.0",
    tier=ProductTier.DEV,
    capabilities=(ModuleCapability.ROUTER,),
    router_module="app.modules.export_import.router",
    prefix="/api/export-import",
    tags=("Legacy Export/Import",),
)
