"""Resource Intake & Integrity Engine.

Ingests candidate material, tags it, fact-checks it, routes it for human
approval, and releases verified, human-approved resources into the compiled
Information Composer resource pool (data/composer_resources.json).

This engine does NOT render tenant-facing output. It is a build-time and
admin-time gate between raw candidate material and the Composer.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app.core.utc import utc_now_iso
from app.modules.resource_intake.schemas import (
    RESOURCE_POOL_SCHEMA_VERSION,
    ApprovedResource,
    ResourceCandidate,
    ResourcePool,
)

logger = logging.getLogger(__name__)

# Runtime pool — deploy-local writable store (data/ is gitignored at runtime
# and dockerignored in the image; writes land here, not on the bundled seed).
DEFAULT_POOL_PATH = Path(__file__).resolve().parent.parent.parent.parent / "data" / "composer_resources.json"
# Bundled seed shipped with the image — hydrates the runtime pool on first use.
# (The original DEFAULT_POOL_PATH used parent³ and pointed at app/data/, which
# held nothing — the loader always returned an empty pool. Pre-existing bug.)
SEED_POOL_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "composer_resources.json"


def _default_pool_path() -> Path:
    return DEFAULT_POOL_PATH


def load_composer_resource_pool(pool_path: Path | None = None) -> ResourcePool:
    """Load the compiled Information Composer resource pool."""
    pool_path = pool_path or _default_pool_path()
    if not pool_path.exists() and pool_path == DEFAULT_POOL_PATH:
        # Runtime pool missing (fresh container, wiped volume) — hydrate from
        # the bundled seed so the compiled pool survives deploys.
        try:
            if SEED_POOL_PATH.exists():
                pool_path.parent.mkdir(parents=True, exist_ok=True)
                pool_path.write_text(SEED_POOL_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        except OSError:
            pass
    if not pool_path.exists():
        return ResourcePool()
    try:
        data = json.loads(pool_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Could not parse resource pool {pool_path}: {exc}") from exc
    return ResourcePool.model_validate(data)


class ResourceIntakeEngine:
    """Runtime / build-time engine for the resource intake pipeline.

    The pipeline is intentionally synchronous and file-backed for v1:
    1. `ingest` — accept a ResourceCandidate.
    2. `tag` — tag with purpose and source_type (already present on candidate).
    3. `fact_check` — external / human verification (placeholder hook).
    4. `route_for_approval` — mark pending human approval.
    5. `approve` / `reject` — human decision.
    6. `release` — write approved items to the compiled pool.
    """

    def __init__(self, pool_path: Path | None = None) -> None:
        self.pool_path = pool_path or _default_pool_path()
        self.candidates: list[ResourceCandidate] = []

    def ingest(self, candidate: ResourceCandidate) -> dict[str, Any]:
        """Stage a candidate resource for the intake pipeline."""
        self.candidates.append(candidate)
        return {
            "status": "staged",
            "source": candidate.source,
            "ai_assisted": candidate.ai_assisted,
            "provenance_label": candidate.provenance_label,
        }

    def tag(self, source: str, purpose_tag: str, source_type: str) -> dict[str, Any]:
        """Update purpose and source_type tags on a staged candidate."""
        for c in self.candidates:
            if c.source == source:
                c.purpose_tag = purpose_tag
                c.source_type = source_type
                return {"status": "tagged", "source": source}
        raise ValueError(f"Candidate {source!r} not found.")

    def fact_check(
        self,
        source: str,
        status: str,
        method: str,
        checked_by: str,
    ) -> dict[str, Any]:
        """Record fact-check status for a staged candidate.

        This is a bookkeeping hook; real verification is a human process.
        """
        for c in self.candidates:
            if c.source == source:
                c.fact_check_status = status
                c.fact_check_method = f"{method} (checked by {checked_by})"
                c.fact_check_date = utc_now_iso()
                return {"status": "fact_checked", "source": source}
        raise ValueError(f"Candidate {source!r} not found.")

    def route_for_approval(self, source: str) -> dict[str, Any]:
        """Mark a verified candidate as pending human approval."""
        for c in self.candidates:
            if c.source == source:
                if c.fact_check_status != "Verified":
                    raise ValueError(
                        f"Candidate {source!r} must be Verified before routing for approval; "
                        f"current status is {c.fact_check_status!r}."
                    )
                c.approval_status = "Pending"
                return {"status": "pending_approval", "source": source}
        raise ValueError(f"Candidate {source!r} not found.")

    def approve(self, source: str, approved_by: str) -> ApprovedResource:
        """Approve a verified candidate and return an ApprovedResource."""
        for c in self.candidates:
            if c.source == source:
                if c.fact_check_status != "Verified":
                    raise ValueError(
                        f"Candidate {source!r} must be Verified before approval."
                    )
                if c.approval_status == "Rejected":
                    raise ValueError(f"Candidate {source!r} was rejected and cannot be approved.")
                c.approval_status = "Approved"
                c.approved_by = approved_by
                return ApprovedResource(
                    source=c.source,
                    source_type=c.source_type,
                    fact_check_status="Verified",
                    fact_check_method=c.fact_check_method,
                    fact_check_date=c.fact_check_date,
                    purpose_tag=c.purpose_tag,
                    ai_assisted=c.ai_assisted,
                    provenance_label=c.provenance_label,
                    approval_status="Approved",
                    approved_by=approved_by,
                    released_at=utc_now_iso(),
                )
        raise ValueError(f"Candidate {source!r} not found.")

    def reject(self, source: str) -> dict[str, Any]:
        """Reject a candidate and remove it from the staging list."""
        for i, c in enumerate(self.candidates):
            if c.source == source:
                c.approval_status = "Rejected"
                self.candidates.pop(i)
                return {"status": "rejected", "source": source}
        raise ValueError(f"Candidate {source!r} not found.")

    def release(self, *approved: ApprovedResource) -> ResourcePool:
        """Write approved resources to the compiled Composer pool."""
        pool = load_composer_resource_pool(self.pool_path)

        # Deduplicate by source, keeping the latest release.
        by_source = {item.source: item for item in pool.items}
        for item in approved:
            by_source[item.source] = item

        pool.version = RESOURCE_POOL_SCHEMA_VERSION
        pool.items = list(by_source.values())
        pool.generated_at = utc_now_iso()

        self.pool_path.parent.mkdir(parents=True, exist_ok=True)
        self.pool_path.write_text(
            json.dumps(pool.model_dump(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        logger.info("Released %d approved resource(s) to %s", len(approved), self.pool_path)
        return pool

    def validate_pool(self, pool_path: Path | None = None) -> dict[str, Any]:
        """Validate the compiled pool without modifying it.

        The serialized pool itself must carry explicit provenance: a boolean
        `ai_assisted` attestation and the visible `provenance_label` matching
        it. Missing, legacy, or mismatched provenance fails in either direction.

        Returns a dict with status 'pass' or 'fail' and a list of violations.
        """
        path = pool_path or self.pool_path
        if not path.exists():
            return {
                "status": "fail",
                "count": 0,
                "ai_assisted_count": 0,
                "human_authored_count": 0,
                "violations": [f"resource pool file is missing: {path}"],
            }

        try:
            pool = load_composer_resource_pool(path)
        except ValidationError as exc:
            violations = []
            for error in exc.errors():
                location = ".".join(str(part) for part in error.get("loc", ())) or "root"
                violations.append(f"{location}: {error.get('msg', 'invalid value')}")
            return {
                "status": "fail",
                "count": 0,
                "ai_assisted_count": 0,
                "human_authored_count": 0,
                "violations": violations,
            }
        except ValueError as exc:
            return {
                "status": "fail",
                "count": 0,
                "ai_assisted_count": 0,
                "human_authored_count": 0,
                "violations": [str(exc)],
            }

        ai_assisted_count = sum(1 for item in pool.items if item.ai_assisted)
        human_authored_count = len(pool.items) - ai_assisted_count

        return {
            "status": "pass",
            "count": len(pool.items),
            "ai_assisted_count": ai_assisted_count,
            "human_authored_count": human_authored_count,
            "violations": [],
        }
