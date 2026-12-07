import pytest

from custom_components.vzug.helpers import name_from_command_key, strip_icons


@pytest.mark.parametrize(
    ("command_key", "name"),
    [
        ("ecomXstatXtotalXclear", "Ecom stat total clear"),
        ("autoXdoorXopener", "Auto door opener"),
        ("ButtonXtone", "Button tone"),
        ("LevelXofXdryness", "Level of dryness"),
        ("AUTO_DOOR_OPENER", "Auto door opener"),
        ("Brightness", "Brightness"),
        ("language", "Language"),
        ("MAX", "Max"),
    ],
)
def test_name_from_command_key(command_key, name):
    assert name_from_command_key(command_key) == name


@pytest.mark.parametrize(
    ("text", "stripped"),
    [
        ("\ue301 97kWh, \ue300 6950ℓ", "97kWh, 6950ℓ"),
        ("\ue301 <0,1 kWh, \ue300 0ℓ ", "<0,1 kWh, 0ℓ"),
        (" 0,7 kWh", "0,7 kWh"),
        ("", ""),
    ],
)
def test_strip_icons(text, stripped):
    assert strip_icons(text) == stripped
