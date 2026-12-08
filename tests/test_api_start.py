"""The API's start runs no DDL (specs/WP-26.md WP26-09): rmp_db's schema changes only through
``python -m app.db.migrate``, so a start of rmp-api takes no lock and creates nothing."""
import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _module(relative: str) -> ast.Module:
    path = REPO / relative
    return ast.parse(path.read_text(encoding="utf-8"), str(path))


def _names(node: ast.AST) -> set:
    """Every name ``node`` refers to, plain or as an attribute: a call and a function passed on (run_sync) alike."""
    return ({child.id for child in ast.walk(node) if isinstance(child, ast.Name)}
            | {child.attr for child in ast.walk(node) if isinstance(child, ast.Attribute)})


def _bound(module: ast.Module) -> set:
    """The names a module defines at its top level."""
    names = set()
    for node in module.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names |= {target.id for target in targets if isinstance(target, ast.Name)}
    return names


def test_the_lifespan_runs_no_ddl():
    lifespans = [node for node in _module("app/api/server.py").body
                 if isinstance(node, ast.AsyncFunctionDef) and node.name == "lifespan"]
    assert len(lifespans) == 1
    assert not {"init_db", "create_all"} & _names(lifespans[0])
    assert not {"init_db", "_MIGRATIONS"} & _bound(_module("app/db/database.py"))
