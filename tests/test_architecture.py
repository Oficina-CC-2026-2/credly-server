"""Guard the dependency direction, independently of HTTP behavior."""
import ast
from pathlib import Path
import sys


def test_inner_layers_depend_only_on_python_and_inner_layers():
    root = Path(__file__).resolve().parents[1] / "app"
    for layer in ("domain", "application"):
        allowed = ("app.domain",) if layer == "domain" else ("app.domain", "app.application")
        for path in (root / layer).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    assert node.level == 0, f"Use explicit imports: {path}"
                    modules = [node.module or ""]
                else:
                    continue
                for module in modules:
                    assert module.split(".")[0] in sys.stdlib_module_names or any(
                        module == prefix or module.startswith(prefix + ".") for prefix in allowed
                    ), f"Forbidden dependency {module} in {path}"
