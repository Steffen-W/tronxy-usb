"""Every translatable text has a German entry with the same placeholders."""

import ast
import string
from pathlib import Path

import pytest

from tronxy_usb import i18n
from tronxy_usb.i18n_de import DE

SRC = Path(__file__).resolve().parents[1] / "src" / "tronxy_usb"


def source_strings() -> set[str]:
    found: set[str] = set()
    for f in SRC.glob("*.py"):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                found.add(node.args[0].value)
    return found


def fields(s: str) -> set[str]:
    return {f for _, f, spec, _ in string.Formatter().parse(s) if f is not None}


def test_every_text_has_a_german_translation() -> None:
    missing = sorted(source_strings() - DE.keys())
    assert not missing, "missing in i18n_de.py:\n" + "\n".join(missing)


def test_no_unused_translations() -> None:
    unused = sorted(DE.keys() - source_strings())
    assert not unused, "unused in i18n_de.py:\n" + "\n".join(unused)


@pytest.mark.parametrize("key", sorted(DE))
def test_placeholders_match(key: str) -> None:
    assert fields(key) == fields(DE[key])


def test_language_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LANGUAGE", "de_DE")
    assert i18n.set_language("auto") == "de"
    assert i18n._("Connect") == "Verbinden"
    i18n.set_language("en")
    assert i18n._("Connect") == "Connect"
