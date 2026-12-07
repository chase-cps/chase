"""Quantifier elimination with z3, for terms without temporal operators.

- ``forall(target, context, drop, types)``: forall p. (context -> target)
- ``exists(target, context, drop, types)``: exists p. (context & target)

Both return terms without the variables p of ``drop``, exact; z3 checks each
result before it is returned. Example (x, y, z reals):

    forall([y != 0], [y > x, z = 1 / y | y = 0], {"y"}, types)  ->  [0 <= x]

``forall_z3`` and ``exists_z3`` take z3 formulas; ``chase_cps.cave`` calls
them on its GR(1) windows. A division a / b by a variable becomes a new
variable k with b != 0 -> k * b = a, as z3 eliminates from polynomials only.
"""

from __future__ import annotations

from fractions import Fraction

from . import ltl
from .backends.z3 import Encoding, _z3 as z3, static

QE_TACTICS = ("qe2", "qe", "qe-nonlinear")     # the last: qe with qe_nonlinear
QE_MS = 60000           # one quantifier elimination
CHECK_MS = 10000        # one validity or satisfiability check
SIMPLIFY_MS = 2000


class EliminationError(ValueError):
    """Raised when the variables cannot be eliminated: a term not GR(1), a
    type that is not supported, or a result that z3 does not give without
    quantifiers."""


def need_z3(operation: str) -> None:
    """Raises EliminationError when z3 is not installed."""
    if z3 is None:
        raise EliminationError(f"{operation} needs z3: pip install chase-cps[z3]")




# The two eliminations ------------------------------------------------------------

def forall_z3(xs: list, context, target):
    """Psi without xs, equivalent to forall xs. (context -> target): it has
    context & Psi -> target, checked. ``context`` is a formula or a list of
    formulas, read as their conjunction."""
    hyp = z3.And(*context) if isinstance(context, list) else context
    return _eliminate(z3.ForAll, xs, z3.Implies(hyp, target),
                      lambda psi: z3.Implies(z3.And(hyp, psi), target))


def exists_z3(xs: list, context, target):
    """Psi without xs, equivalent to exists xs. (context & target): it has
    context & target -> Psi, checked. ``context`` is a formula or a list of
    formulas, read as their conjunction."""
    hyp = z3.And(*(context if isinstance(context, list) else [context]), target)
    return _eliminate(z3.Exists, xs, hyp, lambda psi: z3.Implies(hyp, psi))


def forall(target: list[ltl.Node], context: list[ltl.Node], drop, types: dict) -> list[ltl.Node]:
    """Terms without ``drop``, equivalent to forall drop. (context -> target),
    for terms that read one step only."""
    xs, ctx, phi = _encoded(target, context, set(drop), types)
    return [to_ltl(f) for f in _conjuncts(forall_z3(xs, ctx, phi))]


def exists(target: list[ltl.Node], context: list[ltl.Node], drop, types: dict) -> list[ltl.Node]:
    """Terms without ``drop``, equivalent to exists drop. (context & target),
    for terms that read one step only."""
    xs, ctx, phi = _encoded(target, context, set(drop), types)
    return [to_ltl(f) for f in _conjuncts(exists_z3(xs, ctx, phi))]


def simplify(terms: list[ltl.Node], context: list[ltl.Node], types: dict) -> list[ltl.Node]:
    """The terms, each with the parts that the context makes true or false
    replaced by true or false, and dropped when true: wherever the context
    holds, the result holds iff the terms do. For terms that read one step
    only."""
    _, parts, _ = _encoded([], context, set(), types)
    ctx = z3.And(*parts)
    e = Encoding(types)
    out = []
    for t in terms:
        f = e.formula(t)
        g = _under(ctx, f)
        s = _simplified(g)
        if _valid(z3.Implies(ctx, s == f)):
            g = s
        if z3.is_true(g):
            continue
        out.append(t if g.eq(f) else to_ltl(g))
    return out


def _encoded(target, context, drop: set, types: dict):
    """The variables of ``drop``, the context with their ranges, and the
    target, as z3 terms at step 0."""
    for t in list(target) + list(context):
        if not static(t):
            raise EliminationError(f"{ltl.to_str(t)} reads more than one step: the "
                                   f"elimination takes terms without temporal operators")
    for v, t in types.items():
        if t not in ("bool", "real") and not isinstance(t, tuple):
            raise EliminationError(f"variable {v} has type {t}: the elimination takes "
                                   f"Booleans, reals, and integer ranges")
    e = Encoding(types)
    ctx = e.formula(ltl.conjunction(list(context)))
    phi = e.formula(ltl.conjunction(list(target)))
    for name in drop:
        e.var(name)
    xs = [v for (name, _), v in e.vars.items() if name in drop]
    ranges = [c for (name, _), v in e.vars.items() if name in drop
              and isinstance(types.get(name), tuple)
              for c in (v >= types[name][0], v <= types[name][1])]
    return xs, ranges + [ctx], phi


# z3 ---------------------------------------------------------------------------------

def _eliminate(quantifier, xs, body, sound):
    """The quantifier-free form of quantifier(xs, body). Each result of z3 is
    checked against ``sound`` (the defining implication, which must be
    valid) before it is used: ``simplify`` before ``qe2`` has given wrong
    results (z3 5.1 and 5.3), so it is not run before the elimination.

    A division by a term that is not a number is first replaced by a new
    variable k with b != 0 -> k * b = a, quantified as xs: z3 eliminates
    from polynomials only. Where b = 0 this lets k take any value, which
    is still sound (z3 gives a / 0 some value); ``sound`` is checked on
    this form."""
    if not xs:
        return z3.simplify(body)
    ks, defs, purify = _divisions(body)
    if ks:
        xs = list(xs) + ks
        body = purify(body)
        body = (z3.And(*defs, body) if quantifier is z3.Exists
                else z3.Implies(z3.And(*defs), body))
        check = sound
        sound = lambda psi: z3.Implies(z3.And(*defs), purify(check(psi)))  # noqa: E731
    # With a division, the elimination is nonlinear: qe2 runs out of time.
    tactics = (("qe-nonlinear",) + QE_TACTICS[:-1]) if ks else QE_TACTICS
    for qe in tactics:
        goal = z3.Goal()
        goal.add(quantifier(xs, body))
        if qe == "qe-nonlinear":
            qe = z3.With(z3.Tactic("qe"), qe_nonlinear=True)
        try:
            result = z3.TryFor(z3.Then(qe, "simplify", "ctx-simplify"), QE_MS)(goal)
        except z3.Z3Exception:      # also when QE_MS has passed
            continue
        parts = [z3.And(*g) if len(g) else z3.BoolVal(True) for g in result]
        f = parts[0] if len(parts) == 1 else z3.Or(*parts)
        if _has_quantifier(f) or not _valid(sound(f)):
            continue
        g = _simplified(f)
        return g if _valid(sound(g)) else f
    raise EliminationError(f"z3 could not eliminate {sorted(str(x) for x in xs)} "
                           f"(within {QE_MS // 1000} s for each tactic)")


def _divisions(f):
    """The divisions a / b of f by a term b that is not a number: a new real
    k for each, the conditions b != 0 -> k * b = a, and the function that
    writes k for a / b in a formula."""
    found: dict = {}

    def walk(g):
        if z3.is_app(g) and g.decl().kind() == z3.Z3_OP_DIV:
            b = z3.simplify(g.children()[1])         # 10 is ToReal(10)
            if not (z3.is_rational_value(b) or z3.is_int_value(b)) and g.get_id() not in found:
                found[g.get_id()] = (g, z3.FreshReal("div"))
        if z3.is_app(g):
            for c in g.children():
                walk(c)
    walk(f)
    pairs = list(found.values())
    def purify(h):
        return z3.substitute(h, *pairs) if pairs else h
    defs = [purify(z3.Implies(g.children()[1] != 0, k * g.children()[1] == g.children()[0]))
            for g, k in pairs]
    return [k for _, k in pairs], defs, purify


def _simplified(f):
    """An equivalent formula with the parts implied by the others removed
    (z3 ``ctx-solver-simplify``, within SIMPLIFY_MS), or f."""
    goal = z3.Goal()
    goal.add(f)
    try:
        result = z3.TryFor(z3.Tactic("ctx-solver-simplify"), SIMPLIFY_MS)(goal)
    except z3.Z3Exception:
        return f
    parts = [z3.And(*g) if len(g) else z3.BoolVal(True) for g in result]
    return z3.simplify(parts[0] if len(parts) == 1 else z3.Or(*parts))


def _has_quantifier(f) -> bool:
    if z3.is_quantifier(f):
        return True
    return any(_has_quantifier(c) for c in f.children())


def _valid(f) -> bool:
    """Whether z3 proves f within CHECK_MS. Without an answer f is not
    taken as valid, which keeps every use sound."""
    return _unsat(z3.Not(f))


def _unsat(f) -> bool:
    """Whether z3 proves that f has no model within CHECK_MS."""
    s = z3.Solver()
    s.set("timeout", CHECK_MS)
    s.add(f)
    return s.check() == z3.unsat


# From z3 back to LTL -----------------------------------------------------------

def _step_of(v) -> tuple[str, int]:
    name = v.decl().name()
    if "@" in name:
        base, k = name.rsplit("@", 1)
        return base, int(k)
    return name, 0


def _steps(f) -> set[int]:
    if z3.is_const(f) and f.decl().kind() == z3.Z3_OP_UNINTERPRETED:
        return {_step_of(f)[1]}
    out: set[int] = set()
    for c in f.children():
        out |= _steps(c)
    return out


def _x(node: ltl.Node, k: int) -> ltl.Node:
    for _ in range(k):
        node = ltl.Unary("X", node)
    return node


def _term(f, base: int) -> ltl.Node:
    """An arithmetic term read at step ``base``: a variable one step after
    is primed, n steps before is past(x, n)."""
    if z3.is_rational_value(f) or z3.is_int_value(f):
        value = Fraction(f.as_fraction()) if z3.is_rational_value(f) else Fraction(f.as_long())
        value = ltl.number(value)
        return ltl.Unary("neg", ltl.Num(-value)) if value < 0 else ltl.Num(value)
    if z3.is_const(f) and f.decl().kind() == z3.Z3_OP_UNINTERPRETED:
        name, k = _step_of(f)
        if k == base:
            return ltl.Var(name)
        if k == base + 1:
            return ltl.Var(name, primed=True)
        if k < base:
            return ltl.Unary(f"past {base - k}", ltl.Var(name))
        raise EliminationError(f"{f} cannot be read at step {base}")
    kind = f.decl().kind()
    args = [_term(c, base) for c in f.children()]
    if kind == z3.Z3_OP_TO_REAL:
        return args[0]
    if kind == z3.Z3_OP_UMINUS:
        return ltl.Unary("neg", args[0])
    ops = {z3.Z3_OP_ADD: "+", z3.Z3_OP_SUB: "-", z3.Z3_OP_MUL: "*", z3.Z3_OP_DIV: "/"}
    if kind in ops:
        node = args[0]
        for a in args[1:]:
            node = ltl.Binary(ops[kind], node, a)
        return node
    raise EliminationError(f"the term {f} has no LTL form")


def to_ltl(f) -> ltl.Node:
    """A z3 formula over the values at steps (x, x@1, ...) as a core:
    x@k is X^k x, and an atom comparing numbers of steps k and k+1 is
    X^k of the atom with the variables of step k+1 primed."""
    if z3.is_true(f):
        return ltl.Const(True)
    if z3.is_false(f):
        return ltl.Const(False)
    kind = f.decl().kind()
    if z3.is_const(f) and kind == z3.Z3_OP_UNINTERPRETED:
        name, k = _step_of(f)
        return _x(ltl.Var(name), k)
    args = f.children()
    if kind == z3.Z3_OP_NOT:
        return ltl.Unary("!", to_ltl(args[0]))
    if kind in (z3.Z3_OP_AND, z3.Z3_OP_OR):
        op = "&" if kind == z3.Z3_OP_AND else "|"
        unit, zero = (True, False) if op == "&" else (False, True)
        parts = [to_ltl(a) for a in args]
        if ltl.Const(zero) in parts:
            return ltl.Const(zero)
        parts = [a for a in parts if a != ltl.Const(unit)]
        if not parts:
            return ltl.Const(unit)
        node = parts[0]
        for a in parts[1:]:
            node = ltl.Binary(op, node, a)
        return node
    if kind == z3.Z3_OP_IMPLIES:
        return ltl.Binary("->", to_ltl(args[0]), to_ltl(args[1]))
    if kind == z3.Z3_OP_XOR:
        return ltl.Binary("xor", to_ltl(args[0]), to_ltl(args[1]))
    if kind == z3.Z3_OP_ITE and z3.is_bool(f):
        c, a, b = (to_ltl(x) for x in args)
        return ltl.Binary("|", ltl.Binary("&", c, a), ltl.Binary("&", ltl.Unary("!", c), b))
    if kind in (z3.Z3_OP_EQ, z3.Z3_OP_IFF) and z3.is_bool(args[0]):
        return ltl.Binary("<->", to_ltl(args[0]), to_ltl(args[1]))
    if kind == z3.Z3_OP_DISTINCT and len(args) == 2 and z3.is_bool(args[0]):
        return ltl.Unary("!", ltl.Binary("<->", to_ltl(args[0]), to_ltl(args[1])))
    rel = {z3.Z3_OP_EQ: "=", z3.Z3_OP_DISTINCT: "!=", z3.Z3_OP_LE: "<=", z3.Z3_OP_LT: "<",
           z3.Z3_OP_GE: ">=", z3.Z3_OP_GT: ">"}
    if kind in rel and len(args) == 2:
        steps = _steps(f)
        base = min(steps) if steps else 0
        if steps and max(steps) - base > 1:
            base = max(steps) - 1       # the earlier steps as past(x, n)
        return _x(ltl.Binary(rel[kind], _term(args[0], base), _term(args[1], base)), base)
    raise EliminationError(f"the formula {f} has no LTL form")


def _conjuncts(f) -> list:
    """The conjuncts of f, none for true (or None), f itself for false."""
    if f is None or z3.is_true(f):
        return []
    if z3.is_and(f):
        parts = [c for g in f.children() for c in _conjuncts(g)]
        return [f] if any(z3.is_false(c) for c in parts) else parts
    return [f]



def _under(ctx, f):
    """f with its Boolean parts that ctx makes true or false replaced by true
    or false, so that ctx -> (f <-> result)."""
    if _valid(z3.Implies(ctx, f)):
        return z3.BoolVal(True)
    if _valid(z3.Implies(ctx, z3.Not(f))):
        return z3.BoolVal(False)
    if z3.is_and(f) or z3.is_or(f):
        unit = z3.is_and(f)
        parts = [_under(ctx, c) for c in f.children()]
        parts = [c for c in parts if not (z3.is_true(c) if unit else z3.is_false(c))]
        if not parts:
            return z3.BoolVal(unit)
        g = parts[0] if len(parts) == 1 else (z3.And if unit else z3.Or)(*parts)
        return f if g.eq(f) else g
    if z3.is_not(f):
        g = _under(ctx, f.children()[0])
        return f if g.eq(f.children()[0]) else z3.Not(g)
    return f
