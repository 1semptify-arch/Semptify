"""Portal module registration helper."""

from app.core.module_contracts import FunctionGroupContract, register_function_group

register_function_group(
    FunctionGroupContract(
        module="portal",
        group_name="portal_services",
        title="Portal Services (SSOT)",
        description=(
            "CANONICAL list of services on the semptify.org guest portal. "
            "Returns services projected into the Brad-approved Public and Members "
            "storage-access groups, while preserving category metadata for the "
            "separate services catalog. Each service is a self-contained entry "
            "(name, description, truthful CTA, path). New services are added to "
            "the registry — no rewriting the portal page. Does NOT handle "
            "onboarding; use the module onboarding system for that."
        ),
        inputs=("category?", "service_id?"),
        outputs=("services", "service_groups", "categories", "portal_access"),
        dependencies=("app.modules.portal.registry",),
        deterministic=True,
    )
)
