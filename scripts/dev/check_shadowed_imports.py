"""找出"函数里某处 import X，使 X 成为局部变量，而在它之前就用了 X"的写法。

这类代码只在运行到那条路径时崩（UnboundLocalError），编译器与 pyflakes 都不报。
只看**当前作用域**的语句：嵌套函数里各自的 import 不算到外层。
"""
import ast
import sys
from pathlib import Path

FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _own_nodes(fn):
    """遍历这个函数自己的语句，遇到嵌套 def 就跳过（它的局部变量不算外层的）。"""
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, FUNCS):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def check_file(path: Path):
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, FUNCS):
            continue
        imports: dict[str, int] = {}
        for node in _own_nodes(fn):
            if isinstance(node, ast.Import):
                for a in node.names:
                    imports[a.asname or a.name.split(".")[0]] = node.lineno
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    imports[a.asname or a.name] = node.lineno
        if not imports:
            continue
        for node in _own_nodes(fn):
            if not isinstance(node, ast.Name) or not isinstance(node.ctx, ast.Load):
                continue
            line = imports.get(node.id)
            if line is not None and node.lineno < line:
                out.append((path, node.lineno, fn.name, node.id, line))
    return out


def scan(roots) -> list[tuple]:
    """扫描若干路径，返回所有问题（空列表 = 干净）。测试也用这个入口。"""
    bad: list[tuple] = []
    for root in roots:
        base = Path(root)
        if base.is_file():
            bad.extend(check_file(base))
            continue
        for p in sorted(base.rglob("*.py")):
            if any(part in {".git", "node_modules", "build", "dist",
                            "__pycache__", "_verify"} for part in p.parts):
                continue
            bad.extend(check_file(p))
    return bad


def main(root="."):
    bad = scan(root if isinstance(root, (list, tuple)) else [root])
    for path, line, fn, name, imp in bad:
        print(f"{path}:{line}: {fn}() 在第 {imp} 行 import {name} 之前就用了它")
    return 1 if bad else 0


if __name__ == "__main__":
    targets = sys.argv[1:] or ["app", "main.py", "scripts"]
    sys.exit(main(tuple(targets)))
