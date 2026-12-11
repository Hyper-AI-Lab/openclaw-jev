"""The API's start runs no DDL (specs/WP-26.md WP26-09): rmp_db's schema changes only through
``python -m app.db.migrate``, so a start of rmp-api takes no lock and creates nothing."""
import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _module(relative: str) -> ast.Module:
    path = REPO / relative
    return ast.parse(path.read_text(encoding="utf-8"), str(path))


def _names(node: ast.AST) -> set:
    """Every name ``node`` carries, plain or as an attribute, imported, or given to a def, a class, an argument or a
    keyword: a call and a function passed on (run_sync) alike."""
    names = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        elif isinstance(child, ast.Attribute):
            names.add(child.attr)
        elif isinstance(child, ast.alias):
            names.update(child.name.split("."))
            if child.asname:
                names.add(child.asname)
        elif isinstance(child, ast.ImportFrom) and child.module:
            names.update(child.module.split("."))
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(child.name)
        elif isinstance(child, ast.arg):
            names.add(child.arg)
        elif isinstance(child, ast.keyword) and child.arg:
            names.add(child.arg)
    return names


def _bound(module: ast.Module) -> set:
    """Every name a module binds, at any depth: a def or a class (under an if or a try too), an import, an assignment
    target (a tuple's included), a loop's, a with's, an except's or a match pattern's."""
    names = set()
    for node in ast.walk(module):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.alias):
            names.add(node.asname or node.name.split(".")[0])
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            names.add(node.rest)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
    return names


def test_the_lifespan_runs_no_ddl():
    server = _module("app/api/server.py")
    lifespans = [node for node in server.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan"]
    assert len(lifespans) == 1
    assert not {"init_db", "create_all"} & _names(lifespans[0])
    # Nor anywhere else in the module: an import, a helper the lifespan calls, a startup handler.
    assert not {"init_db", "create_all"} & _names(server)
    assert not {"init_db", "_MIGRATIONS"} & _bound(_module("app/db/database.py"))
