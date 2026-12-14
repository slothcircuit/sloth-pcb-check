"""Firmware <-> board consistency: read pin numbers from firmware sources and compare
them with the copper.

The board is the truth for what is wired; the firmware is the truth for what is driven.
A mismatch means firmware drives the wrong pin, which can short an output or never
reach the part it was meant for.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from .board import Board
from .report import Report


class Constants(dict):
    """Module constants pcbcheck could evaluate. A missing name says why instead of a bare KeyError."""

    def __init__(self, values: dict, path: str):
        super().__init__(values)
        self.path = path

    def __missing__(self, name):
        raise KeyError(f"{name}: not a constant pcbcheck could evaluate in {self.path} "
                       "(it is missing, or depends on hardware, imports, functions or loops)")


class _Unknown(Exception):
    pass


_LIMIT = 100_000  # largest collection / loop the evaluator will build
_SAFE_CALLS = {f.__name__: f for f in (range, len, list, dict, tuple, set, frozenset, sorted, min, max, sum, abs,
                                        int, bool, str, enumerate, zip, reversed, any, all)}
_MUTATORS = {dict: {"update", "setdefault"}, list: {"append", "extend", "insert"}, set: {"add", "update"}}
_BINOPS = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
           ast.FloorDiv: lambda a, b: a // b, ast.Div: lambda a, b: a / b, ast.Mod: lambda a, b: a % b,
           ast.BitOr: lambda a, b: a | b, ast.BitAnd: lambda a, b: a & b, ast.BitXor: lambda a, b: a ^ b,
           ast.LShift: lambda a, b: a << b, ast.RShift: lambda a, b: a >> b, ast.Pow: lambda a, b: a ** b}
_CMPOPS = {ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b, ast.Lt: lambda a, b: a < b,
           ast.LtE: lambda a, b: a <= b, ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b,
           ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
           ast.Is: lambda a, b: a is b, ast.IsNot: lambda a, b: a is not b}


def _sized(v):
    if hasattr(v, "__len__") and not isinstance(v, range) and len(v) > _LIMIT:
        raise _Unknown("too large")
    return v


def _eval(n: ast.AST, env: dict):
    if isinstance(n, ast.Constant):
        return n.value
    if isinstance(n, ast.Name):
        if n.id in env:
            return env[n.id]
        raise _Unknown(n.id)
    if isinstance(n, ast.UnaryOp):
        v = _eval(n.operand, env)
        return {ast.USub: lambda: -v, ast.UAdd: lambda: +v, ast.Not: lambda: not v, ast.Invert: lambda: ~v}[type(n.op)]()
    if isinstance(n, ast.BinOp) and type(n.op) in _BINOPS:
        a, b = _eval(n.left, env), _eval(n.right, env)
        if isinstance(n.op, (ast.Pow, ast.LShift)) and isinstance(b, int) and b > 4096:
            raise _Unknown("too large")
        if isinstance(n.op, ast.Mult) and any(hasattr(x, "__len__") for x in (a, b)) and any(isinstance(x, int) and x > _LIMIT for x in (a, b)):
            raise _Unknown("too large")
        return _sized(_BINOPS[type(n.op)](a, b))
    if isinstance(n, ast.BoolOp):
        v = None
        for x in n.values:
            v = _eval(x, env)
            if isinstance(n.op, ast.And) and not v or isinstance(n.op, ast.Or) and v:
                return v
        return v
    if isinstance(n, ast.Compare):
        left = _eval(n.left, env)
        for op, right_node in zip(n.ops, n.comparators):
            right = _eval(right_node, env)
            if not _CMPOPS[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(n, ast.IfExp):
        return _eval(n.body if _eval(n.test, env) else n.orelse, env)
    if isinstance(n, (ast.Tuple, ast.List, ast.Set)):
        items = []
        for x in n.elts:
            if isinstance(x, ast.Starred):
                items.extend(_eval(x.value, env))
            else:
                items.append(_eval(x, env))
        return _sized({ast.Tuple: tuple, ast.List: list, ast.Set: set}[type(n)](items))
    if isinstance(n, ast.Dict):
        out = {}
        for k, v in zip(n.keys, n.values):
            if k is None:
                out.update(_eval(v, env))
            else:
                out[_eval(k, env)] = _eval(v, env)
        return _sized(out)
    if isinstance(n, ast.Subscript):
        v = _eval(n.value, env)
        if isinstance(n.slice, ast.Slice):
            parts = [None if x is None else _eval(x, env) for x in (n.slice.lower, n.slice.upper, n.slice.step)]
            return v[slice(*parts)]
        return v[_eval(n.slice, env)]
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _SAFE_CALLS and n.func.id not in env:
        args = [_eval(a, env) for a in n.args if not isinstance(a, ast.Starred)]
        if any(isinstance(a, ast.Starred) for a in n.args) or n.keywords and n.func.id != "sorted":
            raise _Unknown("call")
        kw = {k.arg: _eval(k.value, env) for k in n.keywords if k.arg == "reverse"}
        if len(kw) != len(n.keywords):
            raise _Unknown("call")
        if n.func.id == "range" and len(range(*args)) > _LIMIT:
            raise _Unknown("too large")
        return _sized(_SAFE_CALLS[n.func.id](*args, **kw))
    if isinstance(n, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
        out = []
        _comprehend(n, n.generators, dict(env), out)
        if isinstance(n, ast.DictComp):
            return dict(out)
        return set(out) if isinstance(n, ast.SetComp) else list(out)
    raise _Unknown(type(n).__name__)


def _bind(target: ast.AST, value, env: dict):
    if isinstance(target, ast.Name):
        env[target.id] = value
    elif isinstance(target, (ast.Tuple, ast.List)):
        values = list(value)
        if len(values) != len(target.elts) or any(isinstance(t, ast.Starred) for t in target.elts):
            raise _Unknown("unpack")
        for t, v in zip(target.elts, values):
            _bind(t, v, env)
    else:
        raise _Unknown("target")


def _comprehend(n, gens, env, out):
    if not gens:
        out.append((_eval(n.key, env), _eval(n.value, env)) if isinstance(n, ast.DictComp) else _eval(n.elt, env))
        if len(out) > _LIMIT:
            raise _Unknown("too large")
        return
    g = gens[0]
    if g.is_async:
        raise _Unknown("async")
    for v in _eval(g.iter, env):
        inner = dict(env)
        _bind(g.target, v, inner)
        if all(_eval(c, inner) for c in g.ifs):
            _comprehend(n, gens[1:], inner, out)


def _stored(stmts) -> set[str]:
    """Every name a block of statements may bind (assignment, import, def, loop target...)."""
    names = set()
    for s in stmts:
        for n in ast.walk(s):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                names.add(n.id)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(n.name)
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                names |= {(a.asname or a.name).split(".")[0] for a in n.names}
            elif isinstance(n, ast.Expr) and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute) \
                    and isinstance(n.value.func.value, ast.Name):
                names.add(n.value.func.value.id)  # x.update(...) may change x
    return names


def _merge(env: dict, branches: list[dict]):
    """After a branch we could not decide: keep only names every branch agrees on."""
    for k in set(env) | {k for b in branches for k in b}:
        values = [b.get(k, _Unknown) for b in branches]
        if any(v is _Unknown for v in values) or any(v != values[0] or type(v) is not type(values[0]) for v in values):
            env.pop(k, None)
        else:
            env[k] = values[0]


def _run(stmts, env: dict):
    import copy

    for s in stmts:
        try:
            if isinstance(s, ast.Assign):
                value = _eval(s.value, env)
                for t in s.targets:
                    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and isinstance(env.get(t.value.id), (dict, list)):
                        env[t.value.id][_eval(t.slice, env)] = value
                    else:
                        _bind(t, value, env)
            elif isinstance(s, ast.AnnAssign) and s.value is not None and isinstance(s.target, ast.Name):
                env[s.target.id] = _eval(s.value, env)
            elif isinstance(s, ast.AugAssign) and isinstance(s.target, ast.Name):
                env[s.target.id] = _sized(_BINOPS[type(s.op)](_eval(s.target, env), _eval(s.value, env)))
            elif isinstance(s, ast.If):
                try:
                    taken = _eval(s.test, env)
                except _Unknown:
                    branches = [copy.deepcopy(env), copy.deepcopy(env)]
                    _run(s.body, branches[0])
                    _run(s.orelse, branches[1])
                    _merge(env, branches)
                else:
                    _run(s.body if taken else s.orelse, env)
            elif isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and isinstance(s.value.func, ast.Attribute) \
                    and isinstance(s.value.func.value, ast.Name) and s.value.func.value.id in env:
                obj, method = env[s.value.func.value.id], s.value.func.attr
                if method not in _MUTATORS.get(type(obj), ()) or s.value.keywords:
                    raise _Unknown(method)
                getattr(obj, method)(*[_eval(a, env) for a in s.value.args])
                _sized(obj)
            elif isinstance(s, ast.Expr):
                pass  # docstrings and calls into unknown code: never run, bind nothing
            else:
                raise _Unknown(type(s).__name__)  # import, def, loops, try, with...: their names are unknown
        except (_Unknown, ArithmeticError, LookupError, TypeError, ValueError):
            for name in _stored([s]):
                env.pop(name, None)
            if isinstance(s, ast.Assign):
                for t in s.targets:
                    if isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name):
                        env.pop(t.value.id, None)


def python_constants(path: str | Path) -> Constants:
    """Constants of a MicroPython/CPython module, computed from its source without running it.

    Only module-level assignments of literals and arithmetic on them are evaluated (dicts,
    lists, comprehensions, ``range``/``len``/``sorted``..., ``d.update(...)``, and ``if``
    on known values). Imports, functions, loops and anything that touches hardware are
    never executed; names they bind are left out, so asking for them raises KeyError.
    """
    env: dict = {}
    _run(ast.parse(Path(path).read_text(), str(path)).body, env)
    return Constants(env, str(path))


_DEFINE = re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)\s+\(?\s*(0x[0-9a-fA-F]+|\d+)u?\s*\)?\s*(?://.*|/\*.*)?$")


def c_defines(path: str | Path) -> dict[str, int]:
    """Integer ``#define NAME value`` lines of a C header (e.g. a pins.h)."""
    out = {}
    for line in Path(path).read_text().splitlines():
        m = _DEFINE.match(line)
        if m:
            out[m.group(1)] = int(m.group(2), 0)
    return out


def bits(mask: int) -> list[int]:
    return [i for i in range(64) if mask >> i & 1]


def check_pin_map(b: Board, r: Report, wiring: dict[str, str], section: str = "", source: str = "firmware"):
    """``wiring`` maps a connector/part pin label to the MCU pin label the firmware uses for it,
    e.g. {"J1.S4": "U1.GP27"}. Each pair must share copper."""
    sec = section or f"{b.name} / firmware"
    bad = []
    for pin, mcu in wiring.items():
        if mcu not in b.connected(pin):
            bad.append(f"{pin} -> {mcu} (board: {sorted(x for x in b.connected(pin) if x != pin)[:4]})")
    r.check(not bad, sec, f"{len(wiring)} pins in {source} match the copper" + (f"; mismatched: {bad[:4]}" if bad else ""))
