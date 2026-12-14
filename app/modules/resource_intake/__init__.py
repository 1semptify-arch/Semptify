"""Resource Intake & Integrity Engine.

Part 3 of docs/admin/SEMPTIFY_BUILD_CONTRACT.md.

This package does not render any tenant-facing output. It ingests candidate
material, tags it, fact-checks it, routes it for human approval, and releases
verified, human-approved resources into the compiled Information Composer
resource pool (data/composer_resources.json).
"""

from .engine import ResourceIntakeEngine, load_composer_resource_pool
from .schemas import (
    AI_ASSISTED_LABEL,
    HUMAN_AUTHORED_LABEL,
    RESOURCE_POOL_SCHEMA_VERSION,
    ApprovedResource,
    ResourceCandidate,
    ResourcePool,
    provenance_label_for,
)

__all__ = [
    "AI_ASSISTED_LABEL",
    "HUMAN_AUTHORED_LABEL",
    "RESOURCE_POOL_SCHEMA_VERSION",
    "ApprovedResource",
    "ResourceCandidate",
    "ResourcePool",
    "ResourceIntakeEngine",
    "load_composer_resource_pool",
    "provenance_label_for",
]
