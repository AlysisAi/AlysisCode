"""Linux locales installed in the managed computer images for the desktop app languages, and the
person's time zone there."""

import os
import re
from collections.abc import Mapping
from pathlib import Path

APP_LOCALES = {
    "de": "de_DE",
    "el": "el_GR",
    "en": "en_US",
    "es": "es_ES",
    "fr": "fr_FR",
    "zh-CN": "zh_CN",
}


# The computer's own time zone database (Debian's tzdata), read-only in every jail through /usr.
ZONEINFO = Path("/usr/share/zoneinfo")
# An IANA name: "Europe/Athens", "America/Argentina/Buenos_Aires", "UTC". Never a path or a
# POSIX rule ("EST5EDT,M3.2.0"), so TZ can only name a zone the computer has.
_ZONE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_+-]{0,30}(?:/[A-Za-z0-9_+-]{1,30}){0,2}")


def time_zone_name(value: object, *, check_files: bool = True) -> str | None:
    """``value`` when it is an IANA time zone name (and, with ``check_files``, one this computer
    has a file for in ZONEINFO); else None, and the computer keeps UTC."""
    if not isinstance(value, str) or not _ZONE_NAME.fullmatch(value) or ".." in value:
        return None
    if check_files and not (ZONEINFO / value).is_file():
        return None
    return value


def time_zone_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """TZ for the processes a computer starts: the person's time zone, once the computer has been
    told it (the worker sets TZ from the host's browser_start). Empty otherwise."""
    zone = time_zone_name((os.environ if environ is None else environ).get("TZ"))
    return {"TZ": zone} if zone else {}


def locale_environment(language: str | None) -> dict[str, str]:
    locale = APP_LOCALES.get(language)
    if not locale:
        return {}
    return {"LANG": f"{locale}.UTF-8", "LC_ALL": f"{locale}.UTF-8", "LANGUAGE": locale}
