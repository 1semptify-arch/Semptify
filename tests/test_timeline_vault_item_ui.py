"""Regression proof that the retired vault-item type is not a timeline UI affordance."""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TIMELINE_PAGE = REPO_ROOT / "app" / "templates" / "pages" / "timeline.html"
INTERACTIVE_COMPONENT = REPO_ROOT / "static" / "components" / "interactive-timeline.html"


def test_timeline_page_has_no_vault_item_filter_or_renderer_mapping():
    text = TIMELINE_PAGE.read_text(encoding="utf-8")

    assert 'value="vault_item"' not in text
    assert "vault_item" not in text


def test_interactive_timeline_component_has_no_vault_item_chip_default_or_facets():
    text = INTERACTIVE_COMPONENT.read_text(encoding="utf-8")

    assert 'data-type="vault_item"' not in text
    assert "itemTypes: ['document', 'timeline_event', 'calendar_event']" in text
    assert "vault_item" not in text
