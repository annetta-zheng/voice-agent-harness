"""Expressions in the rules file: `call.verified == true && tool == 'commit'`.

A small, safe subset. The text is translated to Python syntax, parsed, and walked: only
comparisons, boolean operators, `in`, literals and dotted names are allowed. Nothing is called
and nothing is imported. A name that does not exist is null when the expression runs, which is
why the rules loader checks every name an expression reads (`paths`) before a call can reach it."""

from __future__ import annotations

import ast
import re

_TOKENS = re.compile(r"""('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")|(&&)|(\|\|)|(!(?!=))|\b(true|false|null)\b""")
_WORDS = {"true": "True", "false": "False", "null": "None"}


class ExprError(ValueError):
    pass


def _translate(text: str) -> str:
    def sub(m: re.Match) -> str:
        if m.group(1):
            return m.group(1)
        if m.group(2):
            return " and "
        if m.group(3):
            return " or "
        if m.group(4):
            return " not "
        return _WORDS[m.group(5)]
    return _TOKENS.sub(sub, text).strip()


_ALLOWED = (ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub, ast.Compare,
            ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Name, ast.Load,
            ast.Attribute, ast.Constant, ast.List, ast.Tuple)


def compile_expr(text: str) -> ast.Expression:
    try:
        tree = ast.parse(_translate(str(text)), mode="eval")
    except SyntaxError as exc:
        raise ExprError(f"cannot parse expression {text!r}: {exc.msg}") from None
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED):
            raise ExprError(f"{type(node).__name__} is not allowed in expression {text!r}")
    return tree


def names(text: str) -> set[str]:
    """Root names an expression reads: {'call', 'settings'}."""
    return {n.id for n in ast.walk(compile_expr(text)) if isinstance(n, ast.Name)}


def paths(text: str) -> set[tuple[str, ...]]:
    """Every dotted name an expression reads, root first: {('call', 'verified'), ('tool',)}."""
    out: set[tuple[str, ...]] = set()

    def walk(node):
        if isinstance(node, (ast.Attribute, ast.Name)):
            parts, cur = [], node
            while isinstance(cur, ast.Attribute):
                parts.append(cur.attr)
                cur = cur.value
            if not isinstance(cur, ast.Name):
                raise ExprError(f"only a name has parts, in expression {text!r}")
            out.add((cur.id, *reversed(parts)))
            return
        for child in ast.iter_child_nodes(node):
            walk(child)

    walk(compile_expr(text))
    return out


def _eval(node, ctx):
    if isinstance(node, ast.Expression):
        return _eval(node.body, ctx)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return ctx.get(node.id)
    if isinstance(node, ast.Attribute):
        base = _eval(node.value, ctx)
        return base.get(node.attr) if isinstance(base, dict) else None
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_eval(e, ctx) for e in node.elts]
    if isinstance(node, ast.UnaryOp):
        value = _eval(node.operand, ctx)
        return (not value) if isinstance(node.op, ast.Not) else -value
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(_eval(v, ctx) for v in node.values)
        return any(_eval(v, ctx) for v in node.values)
    if isinstance(node, ast.Compare):
        left = _eval(node.left, ctx)
        for op, right_node in zip(node.ops, node.comparators):
            right = _eval(right_node, ctx)
            try:
                if isinstance(op, ast.Eq):
                    ok = left == right
                elif isinstance(op, ast.NotEq):
                    ok = left != right
                elif isinstance(op, ast.In):
                    ok = right is not None and left in right
                elif isinstance(op, ast.NotIn):
                    ok = right is None or left not in right
                elif left is None or right is None:
                    ok = False
                elif isinstance(op, ast.Lt):
                    ok = left < right
                elif isinstance(op, ast.LtE):
                    ok = left <= right
                elif isinstance(op, ast.Gt):
                    ok = left > right
                else:
                    ok = left >= right
            except TypeError:
                ok = False
            if not ok:
                return False
            left = right
        return True
    raise ExprError(f"unsupported node {type(node).__name__}")


def evaluate(text_or_tree, ctx: dict):
    tree = text_or_tree if isinstance(text_or_tree, ast.Expression) else compile_expr(text_or_tree)
    return _eval(tree, ctx)


def truthy(text_or_tree, ctx: dict) -> bool:
    return bool(evaluate(text_or_tree, ctx))
