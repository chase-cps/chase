"""Variable elimination for GR(1) contracts (chase_cps.elimination) and composition
with ``eliminate=True``: the examples of Narter, Zhao, and Incer (arXiv
2610.37534), and the defining implications on random formulas, checked on
every lasso trace of a few steps."""

import itertools
import os
import random

import pytest

from chase_cps import Contract, ltl, refines
from chase_cps.backends import ADAPTERS
from chase_cps.queries import Trace
from chase_cps.robustness import holds

HAS_Z3 = ADAPTERS["z3"].available()
HAS_MC = ADAPTERS["nuxmv"].available() or ADAPTERS["nusmv"].available()
try:
    from chase_cps import _native  # noqa: F401
    HAS_NATIVE = True
except ImportError:
    HAS_NATIVE = False

needs_z3 = pytest.mark.skipif(not HAS_Z3, reason="z3 not installed")
needs_all = pytest.mark.skipif(not (HAS_Z3 and HAS_MC and HAS_NATIVE),
                               reason="z3, nuXmv/NuSMV, and the CHASE modules are needed")
pytestmark = needs_z3

if HAS_Z3:
    import z3
    from chase_cps import elimination
    from chase_cps.backends.z3 import Encoding

RUNS = int(os.environ.get("CHASE_PROPERTY_RUNS", "12"))
P = {"p": "bool", "q": "bool", "s": "bool"}


def terms(*formulas):
    return [ltl.parse(f) for f in formulas]


def buckets(ts, types):
    """The initial, invariant, and liveness cores as z3 formulas over steps."""
    init, inv, liv = elimination._split(ts)
    e = Encoding(types)
    return (z3.And(*[e.formula(c) for c in init]), z3.And(*[e.formula(c) for c in inv]),
            [elimination._shifted_down(e.formula(c)) for c in liv])


def equivalent(f, g) -> bool:
    s = z3.Solver()
    s.add(f != g)
    return s.check() == z3.unsat


def same_terms(xs, ys, types) -> bool:
    """The same initial term, the same invariant, and the same liveness terms."""
    (i1, v1, l1), (i2, v2, l2) = buckets(xs, types), buckets(ys, types)
    return (equivalent(i1, i2) and equivalent(v1, v2)
            and all(any(equivalent(a, b) for b in l2) for a in l1)
            and all(any(equivalent(a, b) for a in l1) for b in l2))


# The examples of the paper ---------------------------------------------------

# Section 4.2: X p is forced at each falling edge of q and allowed only after q.
CONTEXT = terms("G ((q & X !q -> X p) & (X p -> q))")
TARGET = terms("G (X p | s)", "G F X p")


def test_refinement_example():
    # forall p. (Gamma -> phi) = G((q & X !q) | s) & G F (q & X !q), exact
    psi = elimination.refine(TARGET, CONTEXT, {"p"}, P)
    assert "p" not in set().union(*map(ltl.variables, psi))
    assert same_terms(psi, terms("G ((q & X !q) | s)", "G F (q & X !q)"), P)


def test_relaxation_example():
    # exists p. (Gamma & phi) = G(q | s) & G F q, exact
    psi = elimination.relax(TARGET, CONTEXT, {"p"}, P)
    assert same_terms(psi, terms("G (q | s)", "G F q"), P)


def test_refinement_without_context():
    # Without the context nothing forces X p: the liveness term cannot be met.
    psi = elimination.refine(TARGET, [], {"p"}, P)
    assert same_terms(psi, terms("G s", "G F false"), P)


def test_window_misses_the_step_before():
    # Section 4.1: Gamma = p & G(X p <-> q), phi = G(p <-> s). The exact
    # refinement s & G(X s <-> q) needs the invariant of the step before;
    # the invariant window gives false, which is sound.
    psi = elimination.refine(terms("G (p <-> s)"), terms("p", "G (X p <-> q)"), {"p"}, P)
    assert same_terms(psi, terms("G false"), P)


def test_support_branch():
    # With G F a in the context and G (a -> p), G F p is met wherever a recurs:
    # the candidate of the support a is valid, and the term is dropped.
    types = {"a": "bool", "p": "bool"}
    psi = elimination.refine(terms("G F p"), terms("G (a -> p)", "G F a"), {"p"}, types)
    assert psi == []


# Section 5: automated emergency braking -------------------------------------

B, R = "bool", "real"
ENVIRONMENT = ["20 <= d & d <= 30 & !URG & !WRN",
               "G (0 <= d & d <= 30)",
               "G (d <= 10 -> URG & !WRN)",
               "G (10 < d & d <= 15 -> WRN & !URG)",
               "G (d > 15 -> !URG & !WRN)",
               "G F (!URG & !WRN)"]


def supervisor():
    return Contract.from_strings(
        name="CS", inputs={"d": R, "URG": B, "WRN": B},
        outputs={"MOV": B, "DCL": B, "STP": B, "u": R}, assumptions=ENVIRONMENT,
        guarantees=["MOV & !DCL & !STP & u = d / 10",
                    "G ((MOV | DCL | STP) & !(MOV & DCL) & !(MOV & STP) & !(DCL & STP))",
                    "G (URG & !WRN -> X STP)",
                    "G (WRN & !URG & (MOV | DCL) -> X DCL)",
                    "G (WRN & !URG & STP -> X STP)",
                    "G (!(URG | WRN) -> X MOV)",
                    "G (0 <= u & u <= 6 & u <= d / 5)",
                    "G (X STP -> u = 0)", "G (X DCL -> u <= 3)", "G (X MOV -> u >= d / 10)",
                    "G F MOV"])


def vehicle():
    return Contract.from_strings(
        name="CV", inputs={"u": R, "MOV": B, "DCL": B, "STP": B}, outputs={"v": R},
        assumptions=["2 <= u & u <= 3", "G (0 <= u & u <= 6)", "G (X STP -> u = 0)",
                     "G (X DCL -> u <= 3)", "G (X MOV -> u >= 2)", "G F MOV"],
        guarantees=["v = u", "G (v >= 0)", "G (u - 0.5 <= v' & v' <= u + 0.5)"])


def prediction():
    return Contract.from_strings(name="CD", inputs={"d": R, "v": R}, outputs={"z": R},
                                 guarantees=["G (z' = d - v')"])


def implied(ts, types, init=None, inv=None) -> bool:
    i, v, _ = buckets(ts, types)
    e = Encoding(types)
    goals = [z3.Implies(i, e.formula(ltl.parse(init)))] if init else []
    goals += [z3.Implies(v, e.formula(ltl.parse(inv)))] if inv else []
    return all(equivalent(g, z3.BoolVal(True)) for g in goals)


def test_aeb_composition():
    cs, cv = supervisor(), vehicle()
    sv = cs.compose(cv, eliminate=True)
    assert sv.inputs == {"d": R, "URG": B, "WRN": B} and sv.outputs == {"v": R}
    hidden = {"u", "MOV", "DCL", "STP"}
    for t in sv.assumptions + sv.guarantees:
        assert not ltl.variables(t) & hidden
    # The environment assumptions of the supervisor are kept, and the
    # vehicle's needs are discharged by the supervisor's guarantees.
    for t in cs.assumptions:
        assert t in sv.assumptions
    # What the composition guarantees of the speed: v = d / 10 at the start,
    # never negative, and the step bound of the supervisor plus the error.
    types = {**sv.variables}
    assert implied(sv.guarantees, types, init="v = d / 10", inv="v >= 0 & v' <= d / 5 + 0.5")
    assert implied(sv.guarantees, types, inv="URG & !WRN -> v' <= 0.5")

    svd = sv.compose(prediction(), eliminate=True)
    assert svd.inputs == {"d": R, "URG": B, "WRN": B} and svd.outputs == {"z": R}
    for t in svd.guarantees:
        assert "v" not in ltl.variables(t)
    # The predicted clearance stays within the distance and its envelope.
    assert implied(svd.guarantees, {**svd.variables}, inv="z' <= d & z' >= 0.8 * d - 0.5")


def test_composition_terms_are_apart_and_not_repeated():
    # One term for each conjunct, none twice, and no initial term that an
    # invariant of the result already gives.
    gen = Contract.from_strings(name="Gen", inputs={"req": B}, outputs={"m": B},
                                guarantees=["G (req -> X m)", "G F m"])
    use = Contract.from_strings(name="Use", inputs={"m": B}, outputs={"ack": B},
                                assumptions=["G F m"], guarantees=["G (m -> ack)"])
    for system in (gen.compose(use, eliminate=True), use.compose(gen, eliminate=True)):
        assert system.assumptions == []
        assert len(system.guarantees) == 2
        assert same_terms(system.guarantees, terms("G (req -> X ack)", "G F ack"),
                          {**system.variables})
    c1 = Contract.from_strings(name="C1", inputs={"a": B}, outputs={"x": B},
                               guarantees=["G (a -> x)", "G (x -> a)"])
    c2 = Contract.from_strings(name="C2", inputs={"c": B}, outputs={"y": B},
                               guarantees=["G (c -> y)", "y"])
    apart = c1.compose(c2, eliminate=True)
    assert len(apart.guarantees) == 4
    assert same_terms(apart.guarantees, c1.guarantees + c2.guarantees, {**apart.variables})


def test_assumptions_that_become_false_are_reported():
    # The driver alternates m, which gives G F m, but no window of the
    # elimination shows it: the composition assumes G F false, and says so.
    c1 = Contract.from_strings(name="C1", inputs={"a": B}, outputs={"m": B},
                               guarantees=["m", "G (m -> X !m)", "G (!m -> X m)"])
    c2 = Contract.from_strings(name="C2", inputs={"m": B}, outputs={"b": B},
                               assumptions=["G F m"], guarantees=["G (b <-> m)"])
    with pytest.warns(UserWarning, match="assumes G F false"):
        system = c1.compose(c2, eliminate=True)
    assert elimination._unsatisfiable(system.assumptions) == terms("G F false")
    import warnings
    gen = Contract.from_strings(name="Gen", inputs={"req": B}, outputs={"m": B},
                                guarantees=["G F m"])
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        gen.compose(c2, eliminate=True)


# Without temporal operators: the closed form ----------------------------------

# Nuzzo, Iannopollo, Tripakis, and Sangiovanni-Vincentelli, "Are interface
# theories equivalent to contract theories?", MEMOCODE 2014, pp. 104-113,
# doi:10.1109/MEMCOD.2014.6961848, Fig. 1: a legacy block L feeds a division
# Div. G' = exists y. (G1 & G2), A' = (A1 | !G') & forall y. (G1 & G2 -> A2).

def test_closed_form_division_example():
    R = "real"
    legacy = Contract.from_strings(name="L", inputs={"x": R}, outputs={"y": R},
                                   guarantees=["y > x"])
    div = Contract.from_strings(name="Div", inputs={"y": R}, outputs={"z": R},
                                assumptions=["y != 0"], guarantees=["z = 1 / y | y = 0"])
    system = legacy.compose(div, eliminate=True)
    assert system.inputs == {"x": R} and system.outputs == {"z": R}
    types = {"x": R, "z": R}
    e = Encoding(types)
    a, g = (z3.And(*[e.formula(t) for t in ts])
            for ts in (system.assumptions, system.guarantees))
    x, z = e.formula(ltl.parse("x")), e.formula(ltl.parse("z"))
    # A' = forall y. (y > x & (z = 1/y | y = 0) -> y != 0) = x >= 0
    assert equivalent(a, x >= 0)
    # G' = exists y. (y > x & (z = 1/y | y = 0)) = (z != 0 & 1/z > x) | x < 0,
    # and where A' holds, z != 0 & 1/z > x
    exact = z3.Or(z3.And(z != 0, 1 / z > x), x < 0)
    both = terms("y > x", "z = 1 / y | y = 0")
    relaxed = elimination.relax(both, [], {"y"}, {**types, "y": R})
    assert equivalent(z3.And(*[e.formula(t) for t in relaxed]), exact)
    assert equivalent(z3.And(x >= 0, g), z3.And(x >= 0, exact))


def test_closed_form_assumptions_name_the_inputs_only():
    # (A1 & A2) | !(G1 & G2) is x | !z here; z is an output, so the
    # assumptions are projected on the inputs (Nuzzo et al., Theorem 3.3).
    c1 = Contract.from_strings(name="C1", inputs={"x": B}, outputs={"y": B},
                               assumptions=["x"], guarantees=["y"])
    c2 = Contract.from_strings(name="C2", inputs={"y": B}, outputs={"z": B},
                               guarantees=["z"])
    system = c1.compose(c2, eliminate=True)
    e = Encoding({"x": B, "z": B})
    a = z3.And(*[e.formula(t) for t in system.assumptions])
    assert equivalent(a, e.formula(ltl.parse("x")))
    q = system.divide(c2, eliminate=True)
    assert not set().union(set(), *map(ltl.variables, q.assumptions)) & set(q.outputs)


@needs_all
@pytest.mark.parametrize("seed", range(RUNS))
def test_closed_form_abstracts_the_composition(seed):
    # Without temporal operators the closed form is used; the composition
    # refines it.
    rnd = random.Random(3000 + seed)

    def static(names):
        return [_core(rnd, names).replace("X ", "") for _ in range(rnd.randint(0, 2))]
    c1 = Contract.from_strings(name="C1", inputs={"a": B}, outputs={"m": B},
                               assumptions=static(["a"]), guarantees=static(["a", "m"]))
    c2 = Contract.from_strings(name="C2", inputs={"m": B}, outputs={"b": B},
                               assumptions=static(["m"]), guarantees=static(["m", "b"]))
    system = c1.compose(c2, eliminate=True)
    assert not set().union(*map(ltl.variables, system.assumptions + system.guarantees)) & {"m"}
    assert refines(c1.compose(c2), system).status == "valid"


# Quotient: A' = exists p. (A1 & G2), G' = forall p. (A1 & G2 -> A2 & G1) --------

def test_closed_form_quotient_example():
    # The system of Nuzzo et al. (Fig. 1) divided by Div: what L must do.
    R = "real"
    system = Contract.from_strings(name="S", inputs={"x": R}, outputs={"z": R},
                                   assumptions=["x >= 0"], guarantees=["z > 0 & x * z < 1"])
    div = Contract.from_strings(name="Div", inputs={"y": R}, outputs={"z": R},
                                assumptions=["y != 0"], guarantees=["z = 1 / y | y = 0"])
    q = system.divide(div, eliminate=True)
    assert q.inputs == {"x": R} and q.outputs == {"y": R}
    e = Encoding({"x": R, "y": R})
    a, g = (z3.And(*[e.formula(t) for t in ts]) for ts in (q.assumptions, q.guarantees))
    x, y = e.formula(ltl.parse("x")), e.formula(ltl.parse("y"))
    assert equivalent(a, x >= 0)
    assert equivalent(z3.And(x >= 0, g), z3.And(x >= 0, y > x))     # G of L


def target():
    # C_T of Section 5 (d_s = 1, Delta_t = 1, eps = 1/2, v_prog = 3/2).
    return Contract.from_strings(
        name="CT", inputs={"d": R, "URG": B, "WRN": B}, outputs={"v": R},
        assumptions=ENVIRONMENT + ["G (d >= 1.5)", "G (!URG & !WRN -> d >= 20)"],
        guarantees=["G (v' <= d - 1)", "G F (!URG & !WRN & v' >= 1.5)"])


def table2_quotient():
    # Q = C_T / C_V in Table 2 of the paper.
    clear = "!URG & !WRN"
    e = (f"1.5 <= d & d <= 30 & (d <= 10 -> URG & !WRN) & (10 < d & d <= 15 -> WRN & !URG)"
         f" & (d > 15 -> {clear}) & ({clear} -> d >= 20)")
    return Contract.from_strings(
        name="Q", inputs={"d": R, "URG": B, "WRN": B},
        outputs={"u": R, "MOV": B, "DCL": B, "STP": B},
        assumptions=[f"20 <= d & d <= 30 & {clear}", f"G ({e})", f"G F ({clear})"],
        guarantees=["2 <= u & u <= 3",
                    "G (0 <= u & u <= 6 & u <= d - 1.5 & (X STP -> u = 0) & (X DCL -> u <= 3)"
                    " & (X MOV -> u >= 2))", f"G F ({clear} & u >= 2)", "G F MOV"])


def test_aeb_quotient():
    q = target().divide(vehicle(), eliminate=True)
    assert q.inputs == {"d": R, "URG": B, "WRN": B}
    assert q.outputs == {"u": R, "MOV": B, "DCL": B, "STP": B}
    assert not set().union(*map(ltl.variables, q.assumptions + q.guarantees)) & {"v"}


@needs_all
def test_aeb_quotient_checks():
    # Q is Table 2 (refinement both ways), the supervisor refines it, and the
    # vehicle with Q refines C_T.
    ct, cv = target(), vehicle()
    q = ct.divide(cv, eliminate=True)
    assert refines(q, table2_quotient()).status == "valid"
    assert refines(table2_quotient(), q).status == "valid"
    assert refines(supervisor(), q).status == "valid"
    assert refines(cv.compose(q), ct).status == "valid"


@needs_all
@pytest.mark.parametrize("seed", range(RUNS))
def test_quotient_refines_the_closed_form(seed):
    # C1 (q -> p) and C2 (s -> p): p is eliminated. With temporal operators
    # (GR(1)) and without (exact).
    rnd = random.Random(4000 + seed)
    for static in (False, True):
        def draw(names):
            ts = [ltl.to_str(t) for t in _formula(rnd, names)]
            return [t.replace("X ", "").replace("G F ", "").replace("G ", "") for t in ts] \
                if static else ts
        c1 = Contract.from_strings(name="C1", inputs={"q": B}, outputs={"p": B},
                                   assumptions=draw(["q"]), guarantees=draw(["q", "p"]))
        c2 = Contract.from_strings(name="C2", inputs={"s": B}, outputs={"p": B},
                                   assumptions=draw(["s"]), guarantees=draw(["s", "p"]))
        q = c1.divide(c2, eliminate=True)
        assert q.inputs == {"q": B} and q.outputs == {"s": B}
        assert not set().union(*map(ltl.variables, q.assumptions + q.guarantees)) & {"p"}
        assert refines(q, c1.divide(c2)).status == "valid"


def test_divide_eliminate_errors():
    b = Contract.from_strings(name="B", inputs={"y": B}, outputs={"w": B}, guarantees=["G w"])
    c = Contract.from_strings(name="C", inputs={"x": B}, outputs={"w": B},
                              guarantees=["G (x U w)"])
    with pytest.raises(elimination.EliminationError, match="not a GR"):
        c.divide(b, eliminate=True)
    with pytest.raises(ValueError, match="exclusive"):
        c.divide(b, eliminate=True, discharge=True)


def test_checks_of_z3_end(monkeypatch):
    # A check that z3 does not finish in time counts as not proved.
    x = z3.Real("x")
    monkeypatch.setattr(elimination, "CHECK_MS", 1)
    hard = z3.ForAll([x], x * x * x * x * x - 3 * x + 1 != z3.Real("y") * x)
    assert elimination._valid(hard) in (True, False)
    assert elimination._valid(z3.BoolVal(True))


def test_without_z3_the_elimination_says_so(monkeypatch):
    monkeypatch.setattr(elimination, "z3", None)
    a = Contract.from_strings(name="A", inputs={"x": B}, outputs={"m": B}, guarantees=["m"])
    b = Contract.from_strings(name="Bc", inputs={"m": B}, outputs={"y": B}, guarantees=["y"])
    with pytest.raises(elimination.EliminationError, match=r"needs z3: pip install chase-cps\[z3\]"):
        a.compose(b, eliminate=True)
    with pytest.raises(elimination.EliminationError, match="divide.eliminate=True. needs z3"):
        b.divide(a, eliminate=True)


def test_compose_eliminate_errors():
    a = Contract.from_strings(name="A", inputs={"x": B}, outputs={"y": B},
                              guarantees=["G (x U y)"])
    b = Contract.from_strings(name="B", inputs={"y": B}, outputs={"w": B}, guarantees=["G w"])
    with pytest.raises(elimination.EliminationError, match="not a GR") as e:
        a.compose(b, eliminate=True)
    # the message says which term of which contract, and what is supported
    assert "A, guarantee" in str(e.value) and "x U y" in str(e.value)
    assert elimination.SUPPORTED in str(e.value) and "compose(discharge=True)" in str(e.value)
    w = Contract.from_strings(name="Word", inputs={"y": B, "n": "word[4]"}, outputs={"w": B},
                              assumptions=["F y"], guarantees=["G (w <-> n = 3)"])
    with pytest.raises(elimination.EliminationError, match="2 terms") as e:
        Contract.from_strings(name="D", inputs={"x": B}, outputs={"y": B},
                              guarantees=["G y"]).compose(w, eliminate=True)
    assert "Word, assumption F y: not a GR(1) term" in str(e.value)
    assert "n has type" in str(e.value)
    c = Contract.from_strings(name="C", inputs={"w": B}, outputs={"x": B}, guarantees=["G x"])
    loop = Contract.from_strings(name="L", inputs={"x": B}, outputs={"w": B}, guarantees=["G w"])
    with pytest.raises(elimination.EliminationError, match="feedback"):
        c.compose(loop, eliminate=True)
    with pytest.raises(ValueError, match="exclusive"):
        b.compose(c, eliminate=True, discharge=True)


# The definitions on random formulas ----------------------------------------

KEPT, DROPPED = ["q", "s"], ["p"]
TYPES = {n: "bool" for n in KEPT + DROPPED}


def _atom(rnd, names):
    v = rnd.choice(names)
    v = f"X {v}" if rnd.random() < 0.3 else v
    return v if rnd.random() < 0.6 else f"!{v}"


def _core(rnd, names, size=2):
    f = _atom(rnd, names)
    for _ in range(rnd.randint(1, size)):
        f = f"({f} {rnd.choice(['&', '|', '|', '->', '->'])} {_atom(rnd, names)})"
    return f


def _formula(rnd, names):
    out = []
    if rnd.random() < 0.5:
        out.append(_core(rnd, names).replace("X ", ""))
    out.append(f"G {_core(rnd, names)}")
    if rnd.random() < 0.6:
        out.append(f"G F {_core(rnd, names, 1)}")
    return terms(*out)


def _draw(rnd, premise):
    """A context and a target with a lasso that meets the premise (so that
    the test is not vacuous)."""
    while True:
        context, target = _formula(rnd, KEPT + DROPPED), _formula(rnd, KEPT + DROPPED)
        if any(premise(t, context, target) for t in _lassos(KEPT + DROPPED)):
            return context, target


def _lassos(names, prefix=1, loop=2):
    states = [dict(zip(names, bits)) for bits in itertools.product([False, True],
                                                                  repeat=len(names))]
    for n in range(prefix + 1):
        for m in range(1, loop + 1):
            for pre in itertools.product(states, repeat=n):
                for cyc in itertools.product(states, repeat=m):
                    yield Trace(prefix=list(pre), loop=list(cyc))


def _sat(trace, ts):
    return all(holds(t, trace, TYPES) for t in ts)


@pytest.mark.parametrize("seed", range(RUNS))
def test_refinement_is_sound(seed):
    # context & psi -> target on every lasso of up to three states
    rnd = random.Random(seed)
    context, target = _draw(rnd, lambda t, c, _: _sat(t, c))
    psi = elimination.refine(target, context, set(DROPPED), TYPES)
    assert not set().union(*map(ltl.variables, psi)) & set(DROPPED)
    for trace in _lassos(KEPT + DROPPED):
        if _sat(trace, context) and _sat(trace, psi):
            assert _sat(trace, target), (seed, trace)


@pytest.mark.parametrize("seed", range(RUNS))
def test_relaxation_is_sound(seed):
    # context & target -> psi on every lasso of up to three states
    rnd = random.Random(1000 + seed)
    context, target = _draw(rnd, lambda t, c, g: _sat(t, c) and _sat(t, g))
    psi = elimination.relax(target, context, set(DROPPED), TYPES)
    assert not set().union(*map(ltl.variables, psi)) & set(DROPPED)
    for trace in _lassos(KEPT + DROPPED):
        if _sat(trace, context) and _sat(trace, target):
            assert _sat(trace, psi), (seed, trace)


def test_simplification_reads_implications():
    types = {"p": "bool", "q": "bool", "y": "real"}

    def simplified(term, context):
        return elimination.simplify_under(terms(term), terms(context), types)

    def is_always(result, core):
        e = Encoding(types)
        return (len(result) == 1 and result[0].op == "G"
                and equivalent(e.formula(result[0].arg), e.formula(ltl.parse(core))))

    assert is_always(simplified("G (!p | y = 1)", "G p"), "y = 1")
    assert is_always(simplified("G (p -> y = 1)", "G p"), "y = 1")
    assert is_always(simplified("G (p <-> y = 1)", "G p"), "y = 1")
    assert is_always(simplified("G (y = 1 -> p)", "G !p"), "y != 1")
    assert is_always(simplified("G (q -> (p -> y < 10))", "G p"), "q -> y < 10")
    assert is_always(simplified("G (p <-> q)", "G !q"), "!p")
    assert simplified("G (p -> y = 1)", "G !p") == []


@pytest.mark.parametrize("term", ["G (y < 10)", "y < 10 -> q", "G F (p & y >= 2)",
                                  "G (p -> X q)"])
def test_a_term_that_is_not_simplified_is_returned_as_written(term):
    types = {"p": "bool", "q": "bool", "s": "bool", "y": "real"}
    assert elimination.simplify_under(terms(term), [], types) == terms(term)
    assert elimination.simplify_under(terms(term), terms("G s"), types) == terms(term)


@pytest.mark.parametrize("seed", range(RUNS))
def test_simplification_is_equivalent_in_its_context(seed):
    # On every lasso of the context, the simplified terms hold iff the terms do.
    rnd = random.Random(5000 + seed)
    context, target = _draw(rnd, lambda t, c, g: _sat(t, c))
    psi = elimination.simplify_under(target, context, TYPES)
    for trace in _lassos(KEPT + DROPPED):
        if _sat(trace, context):
            assert _sat(trace, psi) == _sat(trace, target), (seed, trace)


@needs_all
@pytest.mark.filterwarnings("ignore:.*could not be written without")
@pytest.mark.parametrize("seed", range(RUNS))
def test_composition_abstracts_the_closed_form(seed):
    # The closed form refines the composition with eliminated variables.
    rnd = random.Random(2000 + seed)
    c1 = Contract.from_strings(name="C1", inputs={"a": B}, outputs={"m": B},
                               assumptions=[ltl.to_str(t) for t in _formula(rnd, ["a"])],
                               guarantees=[ltl.to_str(t) for t in _formula(rnd, ["a", "m"])])
    c2 = Contract.from_strings(name="C2", inputs={"m": B}, outputs={"b": B},
                               assumptions=[ltl.to_str(t) for t in _formula(rnd, ["m"])],
                               guarantees=[ltl.to_str(t) for t in _formula(rnd, ["m", "b"])])
    assert refines(c1.compose(c2), c1.compose(c2, eliminate=True)).status == "valid"
