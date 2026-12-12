"""
Documents Module — Document management, processing, and law cross-referencing.

Public API:
    from app.modules.documents import MANIFEST, router
    register_module(app, MANIFEST)

Vault-first upload and processing:
    POST /api/dc/intake/upload/auto              — Canonical tenant upload + read
    POST /api/vault/upload                       — Service-only vault storage upload
    POST /api/documents/process                  — Process an already-vaulted document
    POST /api/dc/intake/process/vault/{vault_id} — Re-run vault-first Pass 1 processing

Documents API:
    GET  /api/documents/                         — List vaulted documents
    GET  /api/documents/{doc_id}                 — Process-local document detail
    GET  /api/documents/{doc_id}/intelligence    — Document intelligence analysis
    GET  /api/documents/laws/                    — Cross-referenced statute list
    GET  /api/documents/laws/{law_id}            — Statute detail
"""

from .manifest import MANIFEST
from .router import router
from .service import *  # noqa: F401,F403

__all__ = ["MANIFEST", "router"]
