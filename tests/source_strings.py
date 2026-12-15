"""Reading the strings a call passes, from a file's syntax tree: for the tests that hold the kinds a file records."""

import ast


def strings(expr: ast.expr) -> set[str]:
    """The strings an expression can be: a literal, or either side of a conditional."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return {expr.value}
    if isinstance(expr, ast.IfExp):
        return strings(expr.body) | strings(expr.orelse)
    return set()
