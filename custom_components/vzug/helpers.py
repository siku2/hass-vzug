"""Naming and text helpers shared by the platforms."""

import re
import unicodedata

_KEY_SEPARATOR = re.compile(r"(?<=[a-z0-9])X(?=[A-Za-z0-9])|_+")


def name_from_command_key(command_key: str) -> str:
    """A readable name for a command the appliance doesn't describe.

    The keys use an 'X' or '_' between words: 'ecomXstatXtotalXclear' becomes
    'Ecom stat total clear', 'AUTO_DOOR_OPENER' becomes 'Auto door opener'.
    """
    words = [word for word in _KEY_SEPARATOR.split(command_key) if word]
    if not words:
        return command_key
    name = " ".join(words)
    if name.isupper():
        name = name.lower()
    return name[0].upper() + name[1:]


def strip_icons(text: str) -> str:
    """Drop the appliance's icon glyphs and the extra spaces around them.

    The glyphs are private use characters from the appliance's own icon font.
    """
    visible = "".join(c for c in text if unicodedata.category(c) != "Co")
    return " ".join(visible.split())
