"""Variable elimination for contracts, with z3.

Composition and quotient with ``eliminate=True`` drop the variables that are
not on the interface of the result (Incer et al., Pacti, ACM TCPS 9(1),
2025). Given a target phi, a context Gamma, and the variables p to drop:

- ``refine(target, context, drop, types)``: terms Psi without p with
  Gamma & Psi -> phi (exactly: forall p. Gamma -> phi);
- ``relax(target, context, drop, types)``: terms Psi without p with
  Gamma & phi -> Psi (exactly: exists p. Gamma & phi);
- ``simplify_under(terms, context, types)``: the terms, simplified where
  the context holds.

The terms are GR(1): initial terms, G f, and G F f, with f using X only. A
term that is not is refused with EliminationError. When neither the target
nor the context has a temporal operator, the results are exact, and z3
checks each of them before it is returned. Example (x, y, z reals):

    refine([y != 0], [y > x, z = 1 / y | y = 0], {"y"}, types)  ->  [0 <= x]

With G and G F the exact answers need not be GR(1). This module follows
Narter, Zhao, and Incer, "Computing GR(1) Assume-Guarantee Contracts" (arXiv
2610.37534, Section 4, Definition 4.1, Algorithms 1 and 2): the initial
term, the invariant, and each liveness term are solved apart, each over the
finite window of steps that it reads, with the invariant of the context at
each of these steps (the shifted invariant). A window is a formula over the
values of the variables at steps 0..h, from which z3 eliminates the
variables. The result is GR(1) and sound: by refinement it implies the
exact answer, by relaxation it is implied by it. It need not be exact: a
term that needs the steps before the window, or two liveness terms at once,
is not used.

The variables are Booleans, reals, and integer ranges; words and
``past(x, n)`` are not supported. A division a / b by a variable becomes a
new variable k with b != 0 -> k * b = a, as z3 eliminates from polynomials
only.
"""

from __future__ import annotations

from fractions import Fraction

from . import ltl
from .backends.z3 import Encoding, _z3 as z3, bounded
from .gr1 import gr1_kind

QE_TACTICS = ("qe2", "qe", "qe-nonlinear")     # the last: qe with qe_nonlinear
QE_MS = 60000           # one quantifier elimination
CHECK_MS = 10000        # one validity or satisfiability check
SIMPLIFY_MS = 2000


SUPPORTED = ("The variable elimination supports GR(1) terms only: an initial term "
             "(with X; no G, F, U, R), G f, and G F f, where f has no temporal operator "
             "but X and x', over Booleans, reals, and integer ranges (no words, no past).")


class EliminationError(ValueError):
    """Raised when the variables cannot be eliminated: a term not GR(1), a
    type that is not supported, or a result that z3 does not give without
    quantifiers."""


def _need_z3(operation: str) -> None:
    """Raises EliminationError when z3 is not installed."""
    if z3 is None:
        raise EliminationError(f"{operation} needs z3: pip install chase-cps[z3]")


# The three operations ------------------------------------------------------------

def refine(target: list[ltl.Node], context: list[ltl.Node], drop, types: dict) -> list[ltl.Node]:
    """GR(1) terms Psi without the variables ``drop`` such that
    context & Psi -> target (Narter et al., arXiv 2610.37534, Algorithm 1).

    The initial term is solved at step 0 with the initial terms of the
    context; the invariant at each step with the shifted invariant of the
    context. Each liveness term G F phi has a recurrent candidate G F psi
    (with the shifted invariant only) and, for each liveness term G F gamma
    of the context, a candidate G psi (with gamma as well); the first valid
    one is kept, else the first one that is satisfiable, else the recurrent
    one.
    """
    drop = set(drop)
    g_init, g_inv, g_liv = _split(context)
    t_init, t_inv, t_liv = _split(target)

    w = _Window(types)
    h = max([_depth(c) for c in t_init + g_init], default=0)
    ctx = z3.And(w.core(ltl.conjunction(g_init)), w.shifted(g_inv, h))
    init = w.forall(drop, ctx, w.core(ltl.conjunction(t_init))) if t_init else None

    inv = None
    if t_inv:
        w = _Window(types)
        phi = ltl.conjunction(t_inv)
        inv = w.forall(drop, w.shifted(g_inv, _depth(phi)), w.core(phi))

    liv = []
    for phi in t_liv:
        w = _Window(types)
        candidates = [("GF", w.forall(drop, w.shifted(g_inv, _depth(phi)), w.core(phi)))]
        for gamma in sorted(g_liv, key=lambda g: (_depth(g), ltl.to_str(g))):
            w = _Window(types)
            h = max(_depth(phi), _depth(gamma))
            candidates.append(("G", w.forall(drop, z3.And(w.shifted(g_inv, h), w.core(gamma)),
                                             w.core(phi))))
        liv.append(_select(candidates))
    return _lift(init, inv, liv)


def relax(target: list[ltl.Node], context: list[ltl.Node], drop, types: dict) -> list[ltl.Node]:
    """GR(1) terms Psi without the variables ``drop`` such that
    context & target -> Psi (Narter et al., arXiv 2610.37534, Algorithm 2).

    The initial term and the invariant are projected over their windows;
    each liveness term of the context and of the target is projected apart,
    and the projections that are true, equivalent to another, or strictly
    implied by another are dropped.
    """
    drop = set(drop)
    g_init, g_inv, g_liv = _split(context)
    t_init, t_inv, t_liv = _split(target)

    w = _Window(types)
    h = max([_depth(c) for c in t_init + g_init], default=0)
    ctx = z3.And(w.core(ltl.conjunction(g_init)), w.shifted(g_inv, h))
    # An empty initial term or invariant is true: its projection still keeps
    # what the context says of the remaining variables.
    init = w.exists(drop, ctx, w.core(ltl.conjunction(t_init)))

    w = _Window(types)
    phi = ltl.conjunction(t_inv)
    inv = w.exists(drop, w.shifted(g_inv, _depth(phi)), w.core(phi))

    projections = []
    for core in dict.fromkeys(g_liv + t_liv):
        w = _Window(types)
        p = w.exists(drop, w.shifted(g_inv, _depth(core)), w.core(core))
        if not _valid(p):
            projections.append(_shifted_down(p))
    return _lift(init, inv, [("GF", p) for p in _strongest(projections)])


def simplify_under(terms: list[ltl.Node], context: list[ltl.Node], types: dict) -> list[ltl.Node]:
    """The GR(1) terms, each equivalent to the one given wherever the
    context holds: the parts of a core that the context makes true or false
    at the steps where the core is read are replaced by true or false (the
    initial term with the initial terms of the context, every core with the
    shifted invariant of the context). The terms that become true are
    dropped. On every trace of the context, the result holds iff the terms
    do, so the guarantees of a saturated contract may be simplified with its
    assumptions."""
    g_init, g_inv, _ = _split(context)
    out = []
    for t in terms:
        kind = gr1_kind(t)
        w = _Window(types)
        if kind == "init" or (kind is None and bounded(t)):
            core, wrap = t, None
            h = max([_depth(c) for c in g_init + [core]])
            ctx = z3.And(w.core(ltl.conjunction(g_init)), w.shifted(g_inv, h))
        elif kind == "safety":
            core, wrap = t.arg, "G"
            ctx = w.shifted(g_inv, _depth(core))
        elif kind == "justice":
            core, wrap = t.arg.arg, "GF"
            ctx = w.shifted(g_inv, _depth(core))
        else:
            raise EliminationError(f"not a GR(1) term: {ltl.to_str(t)}. {SUPPORTED}")
        f = w.core(core)
        g = _under(ctx, f)
        # z3 also writes a formula that it does not shorten in its own form
        # (y < 10 as !(10 <= y)): its result is taken only when shorter.
        s = _simplified(g)
        if _size(s) < _size(g) and _valid(z3.Implies(ctx, s == f)):
            g = s
        if z3.is_true(g):
            continue
        if g.eq(f):
            out.append(t)
            continue
        c = _to_ltl(g)
        out.append(c if wrap is None else ltl.Unary("G", c) if wrap == "G"
                   else ltl.Unary("G", ltl.Unary("F", c)))
    return out


# GR(1) terms -----------------------------------------------------------------

def _split(terms: list[ltl.Node]) -> tuple[list, list, list]:
    """The cores of the initial terms, of the invariants (G f: f), and of the
    liveness terms (G F f: f). As in the paper, an initial term may read the
    next steps (X, no G, F, U, R); slugs, unlike this module, takes initial
    terms without X."""
    init, inv, liv = [], [], []
    for t in terms:
        kind = gr1_kind(t)
        if kind == "init" or (kind is None and bounded(t)):
            init.append(t)
        elif kind == "safety":
            inv.append(t.arg)
        elif kind == "justice":
            liv.append(t.arg.arg)
        else:
            raise EliminationError(f"not a GR(1) term: {ltl.to_str(t)}. {SUPPORTED}")
    for core in init + inv + liv:
        _check_core(core)
    return init, inv, liv


def _check_core(node: ltl.Node) -> None:
    if isinstance(node, ltl.Unary):
        if ltl.function(node) or ltl.bits(node):
            raise EliminationError(f"a word operation or past in {ltl.to_str(node)}. {SUPPORTED}")
        _check_core(node.arg)
    elif isinstance(node, ltl.Binary):
        if node.op in ltl.WORD_OPS:
            raise EliminationError(f"a word operation or past in {ltl.to_str(node)}. {SUPPORTED}")
        _check_core(node.left)
        _check_core(node.right)


def _unsupported(terms: list[ltl.Node], types: dict) -> list[tuple[ltl.Node, str]]:
    """The terms that the elimination does not take, each with the reason."""
    out = []
    for t in terms:
        try:
            _split([t])
        except EliminationError as e:
            out.append((t, str(e).split(". " + SUPPORTED)[0].split(":")[0]))
            continue
        bad = sorted(v for v in ltl.variables(t)
                     if types.get(v) not in ("bool", "real") and not isinstance(types.get(v), tuple))
        if bad:
            out.append((t, ", ".join(f"{v} has type {types.get(v)}" for v in bad)))
    return out


def _depth(node: ltl.Node, d: int = 0) -> int:
    """The number of steps after the first that a core reads (its next depth):
    X and a primed variable each move one step."""
    if isinstance(node, ltl.Var):
        return d + 1 if node.primed else d
    if isinstance(node, ltl.Unary):
        return _depth(node.arg, d + 1 if node.op == "X" else d)
    if isinstance(node, ltl.Binary):
        return max(_depth(node.left, d), _depth(node.right, d))
    return d


def _unsatisfiable(terms: list[ltl.Node]) -> list[ltl.Node]:
    """The terms that no trace meets by themselves: false, G false, and
    G F false, as an elimination writes what it could not solve."""
    false = ltl.Const(False)
    return [t for t in terms
            if t == false or t == ltl.Unary("G", false)
            or t == ltl.Unary("G", ltl.Unary("F", false))]


# One window ------------------------------------------------------------------

class _Window:
    """The formulas of one finite subproblem over the values at steps 0..h."""

    def __init__(self, types: dict):
        for v, t in types.items():
            if t not in ("bool", "real") and not isinstance(t, tuple):
                raise EliminationError(f"variable {v} has type {t}. {SUPPORTED}")
        self.types = types
        self.enc = Encoding(types)

    def core(self, node: ltl.Node, step: int = 0):
        return self.enc.formula(node, step)

    def shifted(self, inv: list[ltl.Node], h: int):
        """The invariant of the context at steps 0..h (Gamma_inv^[0:h])."""
        if not inv:
            return z3.BoolVal(True)
        g = ltl.conjunction(inv)
        return z3.And(*[self.core(g, k) for k in range(h + 1)])

    def copies(self, drop: set[str]) -> list:
        return [v for (name, _), v in self.enc.vars.items() if name in drop]

    def ranges(self, xs: list):
        """The ranges of the integer variables among xs."""
        out = []
        for (name, _), v in self.enc.vars.items():
            t = self.types.get(name)
            if isinstance(t, tuple) and any(v.eq(x) for x in xs):
                out += [v >= t[0], v <= t[1]]
        return z3.And(*out) if out else z3.BoolVal(True)

    def forall(self, drop: set[str], context, phi):
        """Psi without the copies of ``drop`` with context & Psi -> phi."""
        xs = self.copies(drop)
        return _forall_z3(xs, [self.ranges(xs), context], phi)

    def exists(self, drop: set[str], context, phi):
        """Psi without the copies of ``drop`` with context & phi -> Psi."""
        xs = self.copies(drop)
        return _exists_z3(xs, [self.ranges(xs), context], phi)


def _shifted_down(f):
    """A liveness core moved to start at its first step: G F X^k f is G F f."""
    steps = _steps(f)
    k = min(steps) if steps else 0
    if k == 0:
        return f
    pairs = []
    for v in _consts(f):
        name, s = _step_of(v)
        label = name if s == k else f"{name}@{s - k}"
        pairs.append((v, z3.Const(label, v.sort())))
    return z3.substitute(f, *pairs)


def _consts(f) -> list:
    seen, out = set(), []

    def walk(g):
        if z3.is_const(g) and g.decl().kind() == z3.Z3_OP_UNINTERPRETED:
            if g.get_id() not in seen:
                seen.add(g.get_id())
                out.append(g)
            return
        for c in g.children():
            walk(c)
    walk(f)
    return out


def _lift(init, inv, liv: list[tuple[str, object]]) -> list[ltl.Node]:
    """The GR(1) terms of the certificates, without the trivial ones."""
    out = []

    def add(term):
        if term not in out:
            out.append(term)

    # A conjunction is one term for each conjunct: G (a & b) is G a & G b.
    # An initial conjunct that the invariant implies says nothing more.
    always = inv if inv is not None else z3.BoolVal(True)
    for f in _conjuncts(init):
        if z3.is_false(f) or z3.is_true(always) or not _valid(z3.Implies(always, f)):
            add(_to_ltl(f))
    for f in _conjuncts(inv):
        add(ltl.Unary("G", _to_ltl(f)))
    for op, f in liv:
        if z3.is_true(f):
            continue
        if op == "GF":
            add(ltl.Unary("G", ltl.Unary("F", _to_ltl(f))))
        else:
            for c in _conjuncts(f):
                add(ltl.Unary("G", _to_ltl(c)))
    return out


def _select(candidates):
    for op, f in candidates:
        if _valid(f):
            return op, z3.BoolVal(True)
    for op, f in candidates:
        if not _unsat(f):
            return op, _shifted_down(f) if op == "GF" else f
    op, f = candidates[0]
    return op, f


def _strongest(cores: list) -> list:
    """The cores without the equivalent copies and those strictly implied by
    another: G F a implies G F b when a implies b."""
    kept = []
    for c in cores:
        if not any(_valid(c == k) for k in kept):
            kept.append(c)
    out = []
    for b in kept:
        implied = any(_valid(z3.Implies(a, b)) and not _valid(z3.Implies(b, a))
                      for a in kept if a is not b)
        if not implied:
            out.append(b)
    return out


# z3 ---------------------------------------------------------------------------------

def _forall_z3(xs: list, context, target):
    """Psi without xs, equivalent to forall xs. (context -> target): it has
    context & Psi -> target, checked. ``context`` is a formula or a list of
    formulas, read as their conjunction."""
    hyp = z3.And(*context) if isinstance(context, list) else context
    return _eliminate(z3.ForAll, xs, z3.Implies(hyp, target),
                      lambda psi: z3.Implies(z3.And(hyp, psi), target))


def _exists_z3(xs: list, context, target):
    """Psi without xs, equivalent to exists xs. (context & target): it has
    context & target -> Psi, checked. ``context`` is a formula or a list of
    formulas, read as their conjunction."""
    hyp = z3.And(*(context if isinstance(context, list) else [context]), target)
    return _eliminate(z3.Exists, xs, hyp, lambda psi: z3.Implies(hyp, psi))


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


def _under(ctx, f):
    """f with its Boolean parts that ctx makes true or false replaced by true
    or false, so that ctx -> (f <-> result). The parts are those of and, or,
    not, ->, and <->."""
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
        if z3.is_true(g) or z3.is_false(g):
            return z3.BoolVal(z3.is_false(g))
        return f if g.eq(f.children()[0]) else z3.Not(g)
    if z3.is_implies(f):
        a, b = f.children()
        p, q = _under(ctx, a), _under(ctx, b)
        if z3.is_false(p) or z3.is_true(q):
            return z3.BoolVal(True)
        if z3.is_true(p):
            return q
        if z3.is_false(q):
            return z3.Not(p)
        return f if p.eq(a) and q.eq(b) else z3.Implies(p, q)
    if z3.is_eq(f) and z3.is_bool(f.children()[0]):
        a, b = f.children()
        p, q = _under(ctx, a), _under(ctx, b)
        for x, y in ((p, q), (q, p)):
            if z3.is_true(x):
                return y
            if z3.is_false(x):
                return z3.Not(y)
        return f if p.eq(a) and q.eq(b) else p == q
    return f


def _size(f) -> int:
    """The number of operators, variables, and numbers of f; an integer
    read as a real is the integer."""
    own = 0 if z3.is_app(f) and f.decl().kind() == z3.Z3_OP_TO_REAL else 1
    return own + sum(_size(c) for c in f.children())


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


def _to_ltl(f) -> ltl.Node:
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
        return ltl.Unary("!", _to_ltl(args[0]))
    if kind in (z3.Z3_OP_AND, z3.Z3_OP_OR):
        op = "&" if kind == z3.Z3_OP_AND else "|"
        unit, zero = (True, False) if op == "&" else (False, True)
        parts = [_to_ltl(a) for a in args]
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
        return ltl.Binary("->", _to_ltl(args[0]), _to_ltl(args[1]))
    if kind == z3.Z3_OP_XOR:
        return ltl.Binary("xor", _to_ltl(args[0]), _to_ltl(args[1]))
    if kind == z3.Z3_OP_ITE and z3.is_bool(f):
        c, a, b = (_to_ltl(x) for x in args)
        return ltl.Binary("|", ltl.Binary("&", c, a), ltl.Binary("&", ltl.Unary("!", c), b))
    if kind in (z3.Z3_OP_EQ, z3.Z3_OP_IFF) and z3.is_bool(args[0]):
        return ltl.Binary("<->", _to_ltl(args[0]), _to_ltl(args[1]))
    if kind == z3.Z3_OP_DISTINCT and len(args) == 2 and z3.is_bool(args[0]):
        return ltl.Unary("!", ltl.Binary("<->", _to_ltl(args[0]), _to_ltl(args[1])))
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
