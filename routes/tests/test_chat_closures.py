"""
routes/tests/test_chat_closures.py — chat()'s local helpers only read
variables that are already set when they are first called.

_ft() is defined inside chat() and reads some of chat()'s variables when it is
called. A variable set further down than the first _ft() call crashes that
turn with "free variable … referenced before assignment" (15 Dec 2026: a
document "Show more" / menu choice, and the older document-or-products choice,
returned through _ft before _typo_corrections was set). chat() needs the
database, so this reads the source instead of running it.
"""

import ast
from pathlib import Path

CHAT = Path(__file__).resolve().parents[1] / "chat.py"


def _chat_function():
    tree = ast.parse(CHAT.read_text(encoding="utf-8"))
    return next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "chat")


def _own_nodes(fn):
    """Nodes of fn, not of functions nested inside it."""
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                stack.append(child)


def _assigned_lines(fn):
    lines = {}
    for a in fn.args.args + fn.args.kwonlyargs:
        lines.setdefault(a.arg, fn.lineno)
    for node in _own_nodes(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            lines[node.id] = min(lines.get(node.id, node.lineno), node.lineno)
    return lines


def test_ft_reads_only_variables_set_before_its_first_call():
    chat = _chat_function()
    ft = next(n for n in ast.walk(chat) if isinstance(n, ast.FunctionDef) and n.name == "_ft")
    first_call = min(n.lineno for n in _own_nodes(chat)
                     if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_ft")
    in_chat = _assigned_lines(chat)
    in_ft = _assigned_lines(ft)
    borrowed = {n.id for n in ast.walk(ft) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
                and n.id in in_chat and n.id not in in_ft}
    assert "_typo_corrections" in borrowed                        # the check sees what it should
    late = {name: in_chat[name] for name in borrowed if in_chat[name] > first_call}
    assert not late, f"_ft() is first called on line {first_call}, but these are set later: {late}"
