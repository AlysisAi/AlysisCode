"""Linux locales installed in the managed computer images for the desktop app languages."""

APP_LOCALES = {
    "de": "de_DE",
    "el": "el_GR",
    "en": "en_US",
    "es": "es_ES",
    "fr": "fr_FR",
    "zh-CN": "zh_CN",
}


def locale_environment(language: str | None) -> dict[str, str]:
    locale = APP_LOCALES.get(language)
    if not locale:
        return {}
    return {"LANG": f"{locale}.UTF-8", "LC_ALL": f"{locale}.UTF-8", "LANGUAGE": locale}
