"""Deprecated Home Assistant aliases are only reported when the module is first
imported. That happens at collection time, before any test can see the log."""

import ast
import importlib
from pathlib import Path

import pytest

SOURCES = sorted((Path(__file__).parent.parent / "custom_components").rglob("*.py"))


@pytest.mark.parametrize("path", SOURCES, ids=lambda path: path.name)
def test_no_deprecated_imports(path: Path) -> None:
    for node in ast.walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if not node.module.startswith("homeassistant"):
            continue
        module = importlib.import_module(node.module)
        for alias in node.names:
            assert not hasattr(module, f"_DEPRECATED_{alias.name}"), (
                f"{node.module}.{alias.name}"
            )
