"""Read consistent, plain-text locale catalogs without importing the TUI."""

import tomllib
from functools import lru_cache
from importlib.resources import files
from string import Formatter

from cvd.settings import Language


def fields(template: str) -> frozenset[str]:
    return frozenset(name for _, name, _, _ in Formatter().parse(template) if name is not None)


@lru_cache(maxsize=len(Language) + 1)
def _load(directory: str, filename: str) -> dict[str, dict[str, str]]:
    try:
        resource = files("cvd").joinpath(directory, filename)
        with resource.open("rb") as stream:
            groups = tomllib.load(stream)
        return {
            group: {key: text for key, text in items.items() if isinstance(text, str) and text}
            for group, items in groups.items()
            if isinstance(items, dict)
        }
    except (OSError, ValueError):
        return {}


@lru_cache(maxsize=len(Language))
def catalog(language: Language) -> dict[str, str]:
    groups = _load("locales", f"{language.value}.toml")
    titles = _load("tui", "titles.toml").get(language.value, {})
    return {
        f"{group}.{key}": text
        for group, items in {**groups, "title": titles}.items()
        for key, text in items.items()
    }


def startup_message(language: Language, key: str) -> str:
    try:
        message = tr(language, key)
        if message and message != "—":
            return message
    except Exception:
        pass
    return fallback(language)


def fallback(language: Language) -> str:
    return (
        "CVD could not load its messages. Check the installation. [LOCALE]"
        if language == Language.EN
        else "CVD не удалось загрузить сообщения. Проверьте установку. [LOCALE]"
    )


def tr(language: Language, key: str, **values: object) -> str:
    for locale in (language, Language.RU):
        template = catalog(locale).get(key)
        if template:
            try:
                return template.format_map(values)
            except (KeyError, ValueError, IndexError, AttributeError):
                continue
    return catalog(language).get("ui.unavailable", "—")
