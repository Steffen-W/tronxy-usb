"""Minimal translation support: English source strings, German dictionary.

Usage: ``from .i18n import _`` and ``_("Resend from line {n}").format(n=n)``.
The language is chosen once at start-up (``set_language``); "auto" follows the system locale.
"""

import locale
import os

from .i18n_de import DE

LANGUAGES = ("auto", "en", "de")
_lang = "en"


def detect() -> str:
    for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        v = os.environ.get(var, "")
        if v:
            return "de" if v.split(":")[0].lower().startswith("de") else "en"
    try:
        loc = locale.getlocale()[0] or ""
    except ValueError:
        loc = ""
    return "de" if loc.lower().startswith("de") else "en"


def set_language(lang: str) -> str:
    global _lang
    _lang = detect() if lang == "auto" else lang
    return _lang


def language() -> str:
    return _lang


def _(text: str) -> str:
    if _lang == "de":
        return DE.get(text, text)
    return text
