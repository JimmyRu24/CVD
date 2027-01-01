"""Check both resource completeness and fallback without importing translation keys as copy."""

import pytest

from cvd.i18n import catalog, fields, tr
from cvd.settings import Language
from cvd.tui.sections import Section


def test_catalogs_match_and_titles_exist() -> None:
    ru, en = catalog(Language.RU), catalog(Language.EN)
    assert len(ru) > 60 and set(ru) == set(en)
    assert all(f"title.{item.value}" in ru for item in Section)
    for key in ru:
        assert fields(ru[key]) == fields(en[key])
        if key not in {"option.ru", "option.en", "title.first_language"}:
            assert not any(0x410 <= ord(c) <= 0x44F or c in "ёЁ" for c in en[key])
    for language in Language:
        assert tr(language, "option.ru") == "Русский"
        assert tr(language, "option.en") == "English"
        assert tr(language, "ui.path") and tr(
            language, "form.pages", first=1, last=4, total=6
        ).endswith("6")


def test_missing_or_malformed_entry_uses_safe_text(monkeypatch: pytest.MonkeyPatch) -> None:
    english = catalog(Language.EN)
    monkeypatch.delitem(english, "ui.select")
    assert tr(Language.EN, "ui.select") == "Выбрать"
    monkeypatch.setitem(english, "ui.select", "{unknown}")
    assert tr(Language.EN, "ui.select") == "Выбрать"
    assert tr(Language.EN, "missing.private") == "Unavailable in this version"
