"""Unit-test the backend's self-update path whitelist without importing main.py.

Extracts _self_update_target from backend/main.py via AST and executes it with a
temporary PROJECT_ROOT. Confirms the icon file is writable and dangerous paths
are still rejected.
"""

import ast
import os
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = open(os.path.join(ROOT, "backend", "main.py"), encoding="utf-8").read()

tree = ast.parse(SRC)
fn = next(
    n for n in tree.body
    if isinstance(n, ast.FunctionDef) and n.name == "_self_update_target"
)
module = ast.Module(body=[fn], type_ignores=[])
ast.fix_missing_locations(module)

with tempfile.TemporaryDirectory() as tmp:
    ns = {"Path": Path, "PROJECT_ROOT": Path(tmp)}
    exec(compile(module, "<main.py>", "exec"), ns)
    resolve = ns["_self_update_target"]

    allowed = [
        "backend/main.py", "requirements.txt", "README.md",
        "run-windows.bat", "app-icon.b64", "start.sh",
    ]
    rejected = [
        "data/recording.json", ".runtime/python.exe", "../evil.py",
        "/etc/passwd", "backend/../../evil.py", "backend/main.txt",
        "subdir/run-windows.bat", "", "app-icon.ico",
    ]

    for rel in allowed:
        got = resolve(rel)
        assert got is not None, f"should allow: {rel}"
        print(f"  allow: {rel} -> {got.name}")

    for rel in rejected:
        got = resolve(rel)
        assert got is None, f"should REJECT: {rel} -> {got}"
        print(f"  reject: {rel}")

print("WHITELIST CHECKS PASSED")
