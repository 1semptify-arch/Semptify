"""Regression tests for SSOT-backed settings storage-change navigation."""

import re
from pathlib import Path

from jinja2 import Template

from app.core.navigation import navigation
from app.core.page_manifest import PAGE_MANIFEST

REPO_ROOT = Path(__file__).resolve().parents[1]
SETTINGS_TEMPLATE = REPO_ROOT / "app" / "templates" / "pages" / "settings.html"


def _settings_source() -> str:
    return SETTINGS_TEMPLATE.read_text(encoding="utf-8")


def test_storage_setup_stage_is_registered_with_the_manifested_target():
    stage = navigation.get_stage("storage_setup")

    assert stage is not None
    assert stage.path == "/storage-setup"
    assert navigation.resolve_path(stage.path) == "/storage-setup"

    manifest_entry = next((entry for entry in PAGE_MANIFEST if entry.page_id == "storage_setup"), None)
    assert manifest_entry is not None
    assert manifest_entry.route == stage.path
    assert (REPO_ROOT / manifest_entry.source_file).is_file()

    api_export = navigation.to_dict()
    assert api_export["onboarding_flow"]["storage_setup"]["path"] == "/storage-setup"


def test_settings_template_resolves_storage_target_through_navigation_ssot():
    source = _settings_source()

    assert "navigation.get_stage('storage_setup').path | tojson" in source
    expression_match = re.search(r"var\s+storageSetupPath\s*=\s*(\{\{[^}]+\}\});", source)
    assert expression_match is not None
    assert Template(expression_match.group(1)).render(navigation=navigation) == '"/storage-setup"'
    assert source.count("window.location.assign(storageSetupPath)") == 1


def test_settings_template_has_no_hardcoded_storage_setup_url():
    source = _settings_source()

    assert "window.location.href = '/storage-setup'" not in source
    assert 'window.location.href = "/storage-setup"' not in source
    assert "'/storage-setup'" not in source
    assert '"/storage-setup"' not in source
    assert source.count("window.location.assign(") == 1


def test_other_settings_actions_remain_unchanged():
    source = _settings_source()

    assert "fetch('/settings', {" in source
    assert "fetch('/settings/reset', { method: 'POST' })" in source
    assert source.count("window.location.reload()") == 1
    assert "id=\"save-settings-btn\"" in source
    assert "id=\"reset-settings-btn\"" in source
    assert "id=\"change-storage-btn\"" in source
