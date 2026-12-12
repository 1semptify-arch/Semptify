# Backend crew memory

- 2026-12-12 — When adding a destructive Alembic revision on top of same-parent zero-possession branches, collapse the branch heads with a no-op merge migration first; `venv311/Scripts/python.exe -m alembic heads` is the fast read-only proof that the chain really ends at one head.
- 2026-12-12 — In this pre-task-afc584ee base, `module_contract_check` still rewrites `docs/registry/module_contracts_index.json` with platform newlines even under `CI=true`; snapshot bytes before guardrail and restore byte-exact when the normalized generated content matches.
- 2026-12-12 — Direct endpoint regression tests for overlay-backed incident responses can use `SimpleNamespace` objects plus monkeypatched `incident_store` functions; import the module with `importlib.import_module("app.modules.vault.router")` because the package-level `router` name is the exported APIRouter object.
