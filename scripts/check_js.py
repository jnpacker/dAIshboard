#!/usr/bin/env python3
"""Syntax-check the dashboard's JavaScript using esprima (no Node required).

Exits 0 when all public/*.js files parse, 1 on a syntax error, 2 when
esprima is missing. Install it with:

    pip install --user --break-system-packages esprima
"""

import sys
from pathlib import Path

PUBLIC = Path(__file__).resolve().parent.parent / "public"

try:
    import esprima
except ImportError:
    print("esprima is not installed — run: pip install --user --break-system-packages esprima")
    sys.exit(2)


def pattern_names(pattern):
    """Return identifiers bound by a JavaScript parameter/declaration pattern."""
    if pattern.type == "Identifier":
        return {pattern.name}
    if pattern.type in ("AssignmentPattern", "RestElement"):
        target = pattern.left if pattern.type == "AssignmentPattern" else pattern.argument
        return pattern_names(target)
    if pattern.type == "ArrayPattern":
        return set().union(*(pattern_names(item) for item in pattern.elements if item), set())
    if pattern.type == "ObjectPattern":
        names = set()
        for prop in pattern.properties:
            names.update(pattern_names(prop.argument if prop.type == "RestElement" else prop.value))
        return names
    return set()


def function_parameter_conflicts(node):
    """Find function-body let/const/class declarations that redeclare parameters.

    Esprima 4 parses this invalid combination without reporting an early error,
    although browsers reject the entire script before executing it.
    """
    conflicts = []
    if node.type not in ("FunctionDeclaration", "FunctionExpression", "ArrowFunctionExpression"):
        return conflicts

    parameters = set().union(*(pattern_names(param) for param in node.params), set())
    if not parameters or node.body.type != "BlockStatement":
        return conflicts

    for statement in node.body.body:
        names = set()
        if statement.type == "VariableDeclaration" and statement.kind in ("let", "const"):
            for declaration in statement.declarations:
                names.update(pattern_names(declaration.id))
        elif statement.type == "ClassDeclaration" and statement.id:
            names.add(statement.id.name)
        for name in sorted(parameters & names):
            conflicts.append((name, statement.loc.start.line))
    return conflicts


def walk(node):
    """Yield AST nodes recursively."""
    if hasattr(node, "type"):
        yield node
        for key, value in vars(node).items():
            if key == "loc":
                continue
            if isinstance(value, list):
                for item in value:
                    yield from walk(item)
            elif hasattr(value, "type"):
                yield from walk(value)


failed = False
for path in sorted(PUBLIC.glob("*.js")):
    try:
        tree = esprima.parseScript(path.read_text(), loc=True)
        conflicts = [
            (name, line) for node in walk(tree) for name, line in function_parameter_conflicts(node)
        ]
        if conflicts:
            details = ", ".join(f"{name} (line {line})" for name, line in conflicts)
            raise ValueError(f"function parameter redeclared by let/const/class: {details}")
        print(f"OK   {path.relative_to(path.parent.parent)}")
    except Exception as exc:  # noqa: BLE001 — report any parse failure
        failed = True
        print(f"FAIL {path.relative_to(path.parent.parent)}: {exc}")

sys.exit(1 if failed else 0)
