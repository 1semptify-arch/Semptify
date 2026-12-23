"""
Global Search Module Manifest

Self-contained SDK module for metadata-only zero-possession search.
"""

import logging

from app.sdk import ModuleCapability, ModuleManifest, ProductTier

logger = logging.getLogger(__name__)


MANIFEST = ModuleManifest(
    name="search",
    display_name="Global Search",
    description="Metadata-only zero-possession search across vault metadata, timeline, contacts, and law library",
    version="1.0.0",
    tier=ProductTier.CORE,
    capabilities=(ModuleCapability.ROUTER,),
    router_module="app.modules.search.router",
    prefix="/api/search",
    tags=("Global Search",),
)
