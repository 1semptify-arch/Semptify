"""Debug module contract."""

from app.core.module_contracts import FunctionGroupContract, register_function_group

register_function_group(
    FunctionGroupContract(
        module="debug",
        group_name="debug_maintenance",
        title="Debug Maintenance Endpoints (SSOT)",
        description=(
            "Dev-only maintenance endpoints. Force-migrate alembic, add legal "
            "columns, and stamp alembic head require explicit SECURITY_MODE=open "
            "so an absent variable fails closed; seeding a local test user remains "
            "gated by open security mode. Routes return 404 when their gate is closed."
        ),
        inputs=("request",),
        outputs=("result",),
        dependencies=("app.modules.debug.router", "app.core.config"),
        deterministic=False,
        tier="T0",
        allowed_routes=(
            "/debug/force-migrate",
            "/debug/add-legal-columns",
            "/debug/stamp-alembic-head",
            "/debug/seed-test-user",
        ),
        allowed_prefixes=("/debug",),
    )
)
