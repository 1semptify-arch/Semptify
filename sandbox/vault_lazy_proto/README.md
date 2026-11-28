# sandbox/vault_lazy_proto — lazy provisioning + module-declared folders

**Prototype only — NO real onboarding/vault code is touched** (Brad's rule
2026-11-24: modules adapt to the vault, never the vault to them; changes to
`app/modules/onboarding/` or `vault_installer` land only via full-reasoning
change request).

This simulator proves the two queued Phase-1 designs end-to-end:

- `plan-20261124-flagship-onboarding-convert-eager-vault--53b4` — folders
  created on first need, not at onboarding.
- `plan-20261124-f-001-module-declared-vault-folders-modu-6a52` — modules
  declare their folder needs; nested paths resolve; manifest stamps.

## Run it

```powershell
C:\Users\bradc\AppData\Local\Programs\Python\Python311\python.exe `
  sandbox\vault_lazy_proto\test_sim.py
```

Stdlib-only. `test_sim.py` runs 8 assertions and prints PASS/FAIL lines.

## The model it proves

```
module_configs/<module>.json          ← each module declares its needs
        │  { "folder_tree": ["crm", "crm/exports"] }   (relative to Vault/)
        ▼
ModuleFolderRegistry                  ← loads declarations; module subtree
        │                               root = Vault/<module>/ only
        ▼
LazyVaultProvisioner.ensure_module_folders(module, provider)
        │  1. skip if already provisioned (provisioning.json state)
        │  2. walk each declared path segment-by-segment (nested OK)
        │  3. find-or-create each segment via the provider
        │  4. stamp semptify.<module>.manifest.json into each leaf
        ▼
MockProvider                          ← in-memory stand-in for Drive API
```

## Mapping to real code (the future change request)

| Prototype piece | Real counterpart | Real change needed |
|---|---|---|
| `module_configs/` | `app/modules/onboarding/module_configs/` (new) or `modules:` key in role JSONs | New config dir + loader — **change request** |
| `resolve_path()` (nested walk) | `role_config._resolve_leaf` (direct children only) | Extend resolver to nested segments — **change request** |
| `ensure_module_folders()` | `VaultClient.create_folders()` (eager, all-at-once) | New `ensure_module_folders(module)` on vault service; installer already lazy for Filedored — generalize the precedent — **change request** |
| `provisioning.json` state | `PROVISIONING_FILE` constant already exists in `vault_paths.py` | Write/read real provisioning state file — **change request** |
| manifest stamp | app-crm `drivePicker.ensureVaultPath()` client-side equivalent | Server-side stamp writer — module-side, ungated |
