"""
Semptify Module SDK
===================

Import everything you need from here to integrate a new module.

Quick Start:
    from app.sdk import ModuleSDK, ModuleDefinition

    module = ModuleDefinition(name="my_module", ...)
    sdk = ModuleSDK(module)

    @sdk.action("my_action")
    async def my_action(user_id, params, context):
        return {"result": "done"}

    sdk.initialize()

Convert Flask:
    from app.sdk import FlaskConverter
    converter = FlaskConverter()
    converter.convert_file("flask_app.py", "new_module")

Plugins:
    from app.sdk import plugin_manager
    plugin_manager.discover_plugins()
    plugin_manager.load_all()
"""

from importlib import import_module
from typing import Any

# The aggregate SDK surface is intentionally lazy. Python executes this
# package initializer before any ``app.sdk.<subpackage>`` import; eager
# aggregate imports used to make even ``import app.sdk.vault`` pull in
# auth/cookie/config and require SECRET_KEY, violating the vault SDK's
# documented isolation boundary.
_EXPORT_GROUPS = {
    "app.sdk.module_sdk": (
        "ModuleSDK",
        "ModuleDefinition",
        "ActionDefinition",
        "InfoPack",
        "ModuleRequest",
        "ModuleCategory",
        "DocumentType",
        "PackType",
        "BaseModule",
        "create_module",
        "generate_module_template",
    ),
    "app.core.module_sdk": (
        "ModuleCapability",
        "ModuleManifest",
        "InstalledModule",
        "ModuleRegistry",
        "module_registry",
        "register_module",
        "register_tier_modules",
        "get_module_status",
    ),
    "app.core.product_manifest": ("ProductTier",),
    "app.sdk.flask_converter": (
        "FlaskConverter",
        "FlaskAnalyzer",
        "FlaskAnalysis",
    ),
    "app.sdk.plugin_manager": (
        "PluginManager",
        "Plugin",
        "PluginMetadata",
        "PluginStatus",
        "plugin_manager",
    ),
    "app.sdk.auth": (
        "CookieAuth",
        "UserIdComponents",
        "UserRole",
        "generate_token",
        "get_permissions",
        "hash_token",
        "make_user_id",
        "parse_user_id",
        "set_auth_cookie",
        "verify_auth_cookie",
    ),
    "app.sdk.navigation": (
        "get_next_path",
        "get_onboarding_start",
        "get_path",
        "get_reconnect_path",
        "get_stage",
        "is_canonical_path",
    ),
}

_LAZY_EXPORTS = {
    export_name: module_name
    for module_name, export_names in _EXPORT_GROUPS.items()
    for export_name in export_names
}

# These submodule attributes were also visible after the historical eager
# package import. Resolve them lazily too; ``vault`` is intentionally absent
# because it was never imported by the aggregate package initializer.
_LAZY_SUBMODULES = {
    "auth",
    "flask_converter",
    "module_sdk",
    "navigation",
}

__all__ = [
    export_name
    for export_names in _EXPORT_GROUPS.values()
    for export_name in export_names
]


def __getattr__(name: str) -> Any:
    """Resolve one aggregate SDK export on first use."""
    if name in _LAZY_SUBMODULES:
        value = import_module(f"{__name__}.{name}")
        globals()[name] = value
        return value

    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS) | _LAZY_SUBMODULES)


# ``plugin_manager`` is both a submodule name and the historical root export
# for the singleton instance. Import machinery writes the submodule object onto
# this package when the submodule first loads, so bind the singleton once here
# after ``__getattr__`` exists. This is the one eager SDK subsystem; its import
# chain is stdlib plus app.core.utc only, so it does not cross the auth/config,
# FastAPI, SQLAlchemy, middleware, or navigation boundaries the vault SDK
# promises not to touch.
plugin_manager = import_module("app.sdk.plugin_manager").plugin_manager
