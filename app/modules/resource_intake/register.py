"""Resource Intake & Integrity Engine — FunctionGroupContract registration."""

from __future__ import annotations

from app.core.module_contracts import FunctionGroupContract, register_function_group

register_function_group(
    FunctionGroupContract(
        module="resource_intake",
        group_name="operator_intake_flow",
        title="Resource Intake & Integrity Engine — operator intake and approval",
        description=(
            "CANONICAL operator-facing Part 3 intake flow spanning "
            "ResourceIntakeEngine.ingest(), tag(), fact_check(), "
            "route_for_approval(), approve(), reject(), and release(). "
            "Stages a ResourceCandidate with explicit ai_assisted provenance "
            "and a visible matching label, preserves provenance through "
            "tagging and fact-check bookkeeping, requires Verified status "
            "before human approval, records approved_by or rejects the "
            "candidate, and releases only approved resources into the "
            "compiled Composer pool. This internal operator/build flow does "
            "not render tenant-facing output."
        ),
        inputs=("candidate", "approved_by", "pool_path?"),
        outputs=(
            "status",
            "source",
            "ai_assisted",
            "provenance_label",
            "approved_resource",
            "resource_pool",
        ),
        dependencies=(
            "app.modules.resource_intake.engine",
            "app.modules.resource_intake.schemas",
        ),
        deterministic=False,
    )
)

register_function_group(
    FunctionGroupContract(
        module="resource_intake",
        group_name="validate_pool",
        title="Resource Intake & Integrity Engine — validate the Composer resource pool",
        description=(
            "CANONICAL: Loads data/composer_resources.json and confirms every "
            "released item is human-approved, fact-checked, and carries truthful "
            "ai_assisted provenance with a visible matching label. This is the "
            "build-time gate for the Part 3 resource sourcing contract."
        ),
        inputs=("pool_path?",),
        outputs=("status", "count", "ai_assisted_count", "human_authored_count", "violations"),
        dependencies=("app.modules.resource_intake.engine",),
        deterministic=True,
    )
)
