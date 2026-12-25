"""The modules keep to themselves: what one of them marks as private, no other one uses."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import bottega_mcp

MODULES = sorted(Path(bottega_mcp.__file__).parent.glob("*.py"))


@pytest.mark.parametrize("path", MODULES, ids=lambda path: path.stem)
def test_no_module_imports_a_private_name_of_another(path: Path):
    private = [
        f"{node.module}.{name.name}"
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.ImportFrom) and node.level
        for name in node.names
        if name.name.startswith("_") and not name.name.startswith("__")
    ]
    assert private == []
