"""Assume-guarantee contracts over LTL, backed by the CHASE core library."""

from __future__ import annotations

import contextlib
import contextvars
import copy
import json
import os
import re
import sys
import tempfile
import warnings
from dataclasses import dataclass, field, replace
from typing import Iterable, Mapping, Union

from . import ltl, words

# Words that cannot be used as contract or variable names.
RESERVED = frozenset({
    "G", "F", "X", "U", "R", "W", "P", "true", "false", "TRUE", "FALSE", "NAME",
    "CONTRACT", "Assumptions", "Guarantees", "integer", "boolean", "real",
    "variable", "input", "output", "constant", "proposition", "is", "mod", "xor"})



def _is_name(n: str) -> bool:
    return bool(n) and n not in RESERVED and n.replace("_", "a").isalnum() and n[0].isalpha()


def _bad_name(n: str) -> str:
    return (f"{n!r} cannot be used as a name: names start with a letter, contain "
            f"letters, digits and _, and are not keywords of CHASE ({', '.join(sorted(RESERVED))})")


# A variable type: "bool", "real", an integer range (low, high), bounds
# included, or a word: "word[8]" (unsigned), "signed word[8]" (chase_cps.words).
VarType = Union[str, tuple]

_UNBOUNDED = float(2 ** 63 - 1)


def _normalize_type(t) -> VarType:
    if t in ("bool", "boolean", bool, None):
        return "bool"
    if t in ("real", float):
        return "real"
    if words.word_type(t):
        return words.normalize(t)
    if isinstance(t, range):
        return (t.start, t.stop - 1)
    if isinstance(t, (tuple, list)) and len(t) == 2:
        if not all(isinstance(b, (int, float)) and not isinstance(b, bool) and b == int(b)
                   for b in t):
            raise ValueError(f"integer range {t!r} with a bound that is not an integer")
        lo, hi = int(t[0]), int(t[1])
        if lo > hi:
            raise ValueError(f"empty integer range {t!r}")
        return (lo, hi)
    raise ValueError(f"unsupported variable type {t!r}: use 'bool', 'real', (low, high), "
                     "or 'word[n]' ('signed word[n]')")


def _normalize_constants(cs) -> dict:
    if not cs:
        return {}
    out = {}
    for k, v in dict(cs).items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) and \
                type(v).__name__ != "Fraction":
            raise ValueError(f"constant {k!r} = {v!r}: a constant is a number")
        out[str(k)] = ltl.number(v) if isinstance(v, float) else v
    return out


def substitute(node, values: Mapping):
    """The formula with the names in ``values`` replaced by their numbers."""
    if not values:
        return node
    if isinstance(node, ltl.Var) and node.name in values and not node.primed:
        return ltl.Num(values[node.name])
    if isinstance(node, ltl.Unary):
        return ltl.Unary(node.op, substitute(node.arg, values))
    if isinstance(node, ltl.Binary):
        return ltl.Binary(node.op, substitute(node.left, values), substitute(node.right, values))
    return node


def _json_number(v):
    from fractions import Fraction
    if isinstance(v, Fraction):
        return int(v) if v.denominator == 1 else float(v)
    return v


def _constant_declaration(name: str, value) -> str:
    """The declaration of a constant in the logics language."""
    from fractions import Fraction
    if isinstance(value, int) or (isinstance(value, Fraction) and value.denominator == 1):
        return f"integer constant {name} {int(value)};"
    text = ltl.to_chase(ltl.Num(value))
    if not re.fullmatch(r"-?\d+(\.\d+)?", text):
        raise ValueError(f"constant {name} = {value} cannot be written as a decimal number")
    return f"real constant {name} {text};"


def _compose_constants(out: "Contract", c1: "Contract", c2: "Contract") -> None:
    """The constants of a composition, and its terms with their names: the
    closed form of the core library, ((A1 & A2) | !(G1 & G2), G1 & G2) with
    the saturated guarantees."""
    for k in set(c1.constants) & set(c2.constants):
        if c1.constants[k] != c2.constants[k]:
            raise ValueError(f"constant {k} is {c1.constants[k]} in {c1.name} and "
                             f"{c2.constants[k]} in {c2.name}")

    def saturated(c):                  # a composition again: (X, G) for (X | !G, G)
        a, g = c.terms
        a, g = ltl.conjunction(a), ltl.conjunction(g)
        if a == ltl.Const(True):
            return a, g
        rest = [d for d in _disjuncts(a) if d != ltl.Unary("!", g)]
        if len(rest) < len(_disjuncts(a)):
            return (ltl.disjunction(rest) if rest else ltl.Const(False)), g
        return a, ltl.Binary("->", a, g)
    (a1, g1), (a2, g2) = saturated(c1), saturated(c2)
    both = ltl.Binary("&", g1, g2)
    assumption = ltl.Binary("|", ltl.Binary("&", a1, a2), ltl.Unary("!", both))
    out.constants = {**c1.constants, **c2.constants}
    out.parametric = ([assumption], [both])


def _disjuncts(n) -> list:
    if isinstance(n, ltl.Binary) and n.op == "|":
        return _disjuncts(n.left) + _disjuncts(n.right)
    return [n]


def _normalize_vars(vs) -> dict[str, VarType]:
    if vs is None:
        return {}
    if isinstance(vs, Mapping):
        return {str(k): _normalize_type(v) for k, v in vs.items()}
    return {str(k): "bool" for k in vs}


def _normalize_formulas(fs) -> list[ltl.Node]:
    if fs is None:
        return []
    if isinstance(fs, (str, ltl.Const, ltl.Var, ltl.Unary, ltl.Binary)):
        fs = [fs]
    nodes = []
    for f in fs:
        node = ltl.parse(f) if isinstance(f, str) else f
        nodes.extend(ltl.conjuncts(node))
    return nodes


@dataclass
class Contract:
    """An assume-guarantee contract.

    ``assumptions`` and ``guarantees`` are lists of LTL formulas, read as
    conjunctions. Variables are Boolean ("bool"), bounded integers
    (low, high), or reals ("real"). ``constants`` are named numbers that the
    formulas may use (``integer constant k 5;`` in a specification file):
    the terms are written with their values, and ``instantiate`` gives them
    others.
    """

    name: str
    inputs: dict[str, VarType] = field(default_factory=dict)
    outputs: dict[str, VarType] = field(default_factory=dict)
    assumptions: list[ltl.Node] = field(default_factory=list)
    guarantees: list[ltl.Node] = field(default_factory=list)
    # How the contract was computed: (operation, operands), set by the
    # operations of the algebra (see _recorded); chase_cps.viz draws it.
    origin: tuple | None = field(default=None, compare=False, repr=False)
    # The results of the checks run on the contract, with what it said then
    # (see _remembered); chase_cps.viz draws those that still hold.
    results: dict = field(default_factory=dict, compare=False, repr=False)
    # Named constants (name -> number): the terms above have their values;
    # ``parametric`` keeps the terms with the names, (assumptions,
    # guarantees), for ``instantiate`` and chase_cps.repair.
    constants: dict = field(default_factory=dict)
    parametric: tuple | None = field(default=None, compare=False, repr=False)

    def says(self) -> str:
        """What the contract says, without its name: its variables and its
        terms. A check run on the contract holds while this stays the same."""
        return json.dumps([sorted((k, str(v)) for k, v in self.inputs.items()),
                           sorted((k, str(v)) for k, v in self.outputs.items()),
                           [ltl.to_str(a) for a in self.assumptions],
                           [ltl.to_str(g) for g in self.guarantees]])

    def checked(self, context=None) -> list:
        """The results of the checks run on the contract that still hold, with
        the context given (or with none, which hold in any context): [(check,
        other contract or None, result)], the latest of each check. A result
        no longer holds when the contract, or the other contract of a
        refinement, has changed since."""
        now, out, want = self.says(), [], _context_key(context)
        for (kind, _, ctx), (said, other, other_said, result) in self.results.items():
            if said == now and ctx in (None, want) and (other is None or other.says() == other_said):
                out.append((kind, other, result))
        return out

    # Construction ------------------------------------------------------------

    @classmethod
    def from_strings(cls, inputs=None, outputs=None, assumptions=None,
                     guarantees=None, name: str = "C", constants=None) -> "Contract":
        """Build a contract from formulas in the standard LTL syntax.

        >>> c = Contract.from_strings(inputs=["req"], outputs=["grant"],
        ...                           assumptions=["G F !req"],
        ...                           guarantees=["G (req -> F grant)"])

        ``constants`` names numbers that the formulas use, such as
        ``{"limit": 4}`` for ``x <= limit``.
        """
        a, g = _normalize_formulas(assumptions), _normalize_formulas(guarantees)
        c = cls(name=name, inputs=_normalize_vars(inputs), outputs=_normalize_vars(outputs))
        c._set_terms(a, g, _normalize_constants(constants))
        c.validate()
        return c

    def _set_terms(self, assumptions, guarantees, constants) -> None:
        """The terms with the names of the constants, and their values."""
        used = ltl.variables(ltl.conjunction(list(assumptions) + list(guarantees)))
        self.constants = {k: v for k, v in constants.items() if k in used}
        self.parametric = (list(assumptions), list(guarantees)) if self.constants else None
        self.assumptions = [substitute(f, self.constants) for f in assumptions]
        self.guarantees = [substitute(f, self.constants) for f in guarantees]

    def instantiate(self, values: Mapping, name: str | None = None) -> "Contract":
        """The contract with other values of its constants."""
        unknown = sorted(set(values) - set(self.constants))
        if unknown:
            raise ValueError(f"{', '.join(unknown)}: not constants of {self.name} "
                             f"(its constants: {', '.join(sorted(self.constants)) or 'none'})")
        a, g = self.parametric or (self.assumptions, self.guarantees)
        c = Contract(name or self.name, dict(self.inputs), dict(self.outputs))
        c._set_terms(a, g, {**self.constants, **_normalize_constants(values)})
        return c

    @property
    def terms(self) -> tuple:
        """(assumptions, guarantees) with the names of the constants."""
        if self.parametric is None:
            return list(self.assumptions), list(self.guarantees)
        return list(self.parametric[0]), list(self.parametric[1])

    @classmethod
    def from_pychase(cls, pc, shared=(), stable: bool = False) -> "Contract":
        """Convert a contract of the CHASE core library. ``shared`` are the
        declarations of the system (outside the contracts) that the contract
        may use. ``stable`` sorts the terms by their text: the domain-specific
        language gives them in an order that changes from run to run."""
        from ._native import representation as R
        inputs, outputs, generic, constants = {}, {}, {}, {}
        for d in list(shared) + list(pc.declarations):
            name = d.getName().getString()
            t = d.getType()
            kind = type(t).__name__
            if kind not in ("Integer", "Boolean", "Real"):
                raise ValueError(f"{name!r} has the type {kind}: only Boolean, integer, "
                                 "and real variables are supported")
            if type(d).__name__ == "Constant":
                constants[name] = ltl.number(d.getValue().getValue())
                continue
            # A real without a range has the bounds -+infinity of the core library
            # (the largest int64).
            if kind == "Real" and (t.getMin() > -_UNBOUNDED or t.getMax() < _UNBOUNDED):
                raise ValueError(f"{name!r} is a real with a range: write the range as an "
                                 "assumption or a guarantee instead")
            if kind == "Integer":
                vtype = (t.getMin(), t.getMax())
            else:
                vtype = "real" if kind == "Real" else "bool"
            causality = d.getCausality()
            if causality == R.causality_t.input:
                inputs[name] = vtype
            elif causality == R.causality_t.generic:   # e.g. a proposition, inlined
                generic[name] = vtype
            else:
                outputs[name] = vtype

        def value(node):    # constants are replaced by their values
            return substitute(node, constants)

        def terms(domain_map) -> list[ltl.Node]:
            out = []
            for domain, spec in domain_map.items():
                # the formulas only: the DSL also puts its architecture there, as a graph
                if type(spec).__name__ == "Graph":
                    continue
                out.extend(ltl.conjuncts(ltl.from_pychase(spec)))
            return sorted(out, key=ltl.to_str) if stable else out

        assumptions, guarantees = terms(pc.assumptions), terms(pc.guarantees)
        used = ltl.variables(ltl.conjunction([value(t) for t in assumptions + guarantees]))
        outputs.update({k: v for k, v in generic.items() if k in used})
        c = cls(name=pc.getName().getString(), inputs=inputs, outputs=outputs)
        c._set_terms(assumptions, guarantees, constants)
        return c

    def validate(self) -> None:
        clash = sorted(set(self.constants) & set(self.variables))
        if clash:
            raise ValueError(f"names both constants and variables: {clash} (contract {self.name})")
        for n in [self.name] + list(self.variables) + list(self.constants):
            if not _is_name(n):
                raise ValueError(_bad_name(n))
        both = set(self.inputs) & set(self.outputs)
        if both:
            raise ValueError(f"variables both input and output: {sorted(both)}")
        declared = self.variables
        for f in self.assumptions + self.guarantees:
            missing = ltl.variables(f) - set(declared)
            if missing:
                raise ValueError(f"undeclared variables {sorted(missing)} in "
                                 f"{ltl.to_str(f)!r} (contract {self.name})")
        if words.has_words(declared):
            for f in self.assumptions + self.guarantees:
                try:
                    words.check(f, declared)
                except words.WordTypeError as e:
                    raise ValueError(f"{e} (in {ltl.to_str(f)!r}, contract {self.name})") \
                        from None

    # Views -------------------------------------------------------------------

    @property
    def variables(self) -> dict[str, VarType]:
        return {**self.inputs, **self.outputs}

    @property
    def assumption(self) -> ltl.Node:
        return ltl.conjunction(self.assumptions)

    @property
    def guarantee(self) -> ltl.Node:
        return ltl.conjunction(self.guarantees)

    @property
    def saturated_guarantee(self) -> ltl.Node:
        """A -> G. When A is X | !G (a composition is), A -> G is G: the
        guarantee is saturated already, and is not written twice (folded
        compositions would double in size at each step)."""
        if not self.assumptions:
            return self.guarantee
        g = self.guarantee
        if ltl.Unary("!", g) in _disjuncts(self.assumption):
            return g
        return ltl.Binary("->", self.assumption, g)

    def robustness(self, trace) -> dict:
        """How much a trace satisfies the assumptions, the guarantees, and
        the contract (A -> G); see ``chase_cps.robustness``."""
        from .robustness import robustness
        v = self.variables
        return {"assumptions": robustness(self.assumption, trace, v),
                "guarantees": robustness(self.guarantee, trace, v),
                "contract": robustness(self.saturated_guarantee, trace, v)}

    def to_dict(self) -> dict:
        def t(v):
            return v if isinstance(v, str) else list(v)
        return {"name": self.name,
                "inputs": {k: t(v) for k, v in self.inputs.items()},
                "outputs": {k: t(v) for k, v in self.outputs.items()},
                "assumptions": [ltl.to_str(f) for f in self.terms[0]],
                "guarantees": [ltl.to_str(f) for f in self.terms[1]],
                **({"constants": {k: _json_number(v) for k, v in self.constants.items()}}
                   if self.constants else {})}

    @classmethod
    def from_dict(cls, d: Mapping) -> "Contract":
        def t(v):
            return tuple(v) if isinstance(v, list) else v
        return cls.from_strings(
            inputs={k: t(v) for k, v in (d.get("inputs") or {}).items()},
            outputs={k: t(v) for k, v in (d.get("outputs") or {}).items()},
            assumptions=d.get("assumptions") or [],
            guarantees=d.get("guarantees") or [], name=d.get("name", "C"),
            constants=d.get("constants"))

    def __str__(self) -> str:
        lines = [f"CONTRACT {self.name}"]
        for k, v in self.variables.items():
            kind = "input" if k in self.inputs else "output"
            lines.append(f"  {kind} {k} : {v if isinstance(v, str) else f'{v[0]}..{v[1]}'}")
        lines.append("  Assumptions:")
        lines += [f"    {ltl.to_str(f)}" for f in self.assumptions] or ["    true"]
        lines.append("  Guarantees:")
        lines += [f"    {ltl.to_str(f)}" for f in self.guarantees] or ["    true"]
        return "\n".join(lines)

    # CHASE core library ------------------------------------------------------

    def to_logics(self) -> str:
        """The contract in the logics language of CHASE (as read by logics_tool)."""
        found = sorted(v for v, t in self.variables.items() if words.word_type(t))
        if found:
            raise ValueError(f"word variables ({', '.join(found)}) are not in the logics "
                             f"language of CHASE (contract {self.name})")
        lines = [f"CONTRACT {self.name}:"]
        for k, v in self.variables.items():
            kind = "input" if k in self.inputs else "output"
            typ = {"bool": "boolean", "real": "real"}.get(v) or f"integer ({v[0]}:{v[1]})"
            lines.append(f"    {kind} {typ} variable {k};")
        for k, v in self.constants.items():
            lines.append(f"    {_constant_declaration(k, v)}")
        a, g = self.terms
        lines.append("    Assumptions:")
        lines += [f"        {ltl.to_chase(f)};" for f in a] or ["        true;"]
        lines.append("    Guarantees:")
        lines += [f"        {ltl.to_chase(f)};" for f in g] or ["        true;"]
        return "\n".join(lines) + "\n"

    def to_pychase(self):
        """Parse the contract with the CHASE core library and return the
        pychase ``Contract`` (the CHASE objects are never freed)."""
        return _parse_contracts([self])[self.name]

    # Signature ---------------------------------------------------------------

    def rename(self, mapping: Mapping[str, str], name: str | None = None) -> "Contract":
        """The same contract with the variables renamed (old name -> new name)."""
        def ren(node):
            if isinstance(node, ltl.Var):
                return ltl.Var(mapping.get(node.name, node.name), node.primed)
            if isinstance(node, ltl.Unary):
                return ltl.Unary(node.op, ren(node.arg))
            if isinstance(node, ltl.Binary):
                return ltl.Binary(node.op, ren(node.left), ren(node.right))
            return node
        c = Contract(name or self.name,
                     {mapping.get(k, k): v for k, v in self.inputs.items()},
                     {mapping.get(k, k): v for k, v in self.outputs.items()})
        a, g = self.terms
        c._set_terms([ren(f) for f in a], [ren(f) for f in g], self.constants)
        c.validate()
        return c

    def shares_io_with(self, other: "Contract") -> bool:
        """Same inputs and outputs, with the same types."""
        return self.inputs == other.inputs and self.outputs == other.outputs

    def can_compose_with(self, other: "Contract") -> bool:
        """No variable is an output of both contracts, and the shared
        variables have the same type."""
        if set(self.outputs) & set(other.outputs):
            return False
        return all(self.variables[v] == other.variables[v]
                   or isinstance(self.variables[v], tuple) and isinstance(other.variables[v], tuple)
                   for v in set(self.variables) & set(other.variables))   # integers of two ranges: joined

    # Contract algebra (computed by the CHASE core library) -------------------

    def simplify(self, name: str | None = None, nots: bool = True,
                 temporal_operators: bool = True) -> "Contract":
        """The contract with its formulas simplified by the core library (the
        simplify command of logics_tool): the negations are moved towards the
        atoms (nots), and the temporal operators are grouped
        (temporal_operators): G f & G g becomes G (f & g), F f | F g becomes
        F (f | g), X f & X g becomes X (f & g). The contract is equivalent."""
        from ._native import utilities
        abstraction = words.Abstraction()
        holder = _parse_contracts([abstraction.contract(self)])
        try:
            pc = holder[self.name]
            utilities.simplify(pc, utilities.simplify_options(nots, temporal_operators))
            out = abstraction.restore(Contract.from_pychase(pc))
        finally:
            holder.free()
        out.name = name or self.name
        out.inputs = {v: t for v, t in out.variables.items() if v in self.inputs}
        out.outputs = {v: t for v, t in out.variables.items() if v not in self.inputs}
        return out

    def saturate(self, name: str | None = None) -> "Contract":
        """Saturation: the equivalent contract (A, A -> G)."""
        guarantees = [self.saturated_guarantee] if self.assumptions else list(self.guarantees)
        return Contract(name or self.name, dict(self.inputs), dict(self.outputs),
                        list(self.assumptions), guarantees)

    def compose(self, other: "Contract", name: str | None = None, discharge: bool = False,
                backend: str = "auto", eliminate: bool = False, **options) -> "Contract":
        """Parallel composition; variables with the same name are connected.

        By default the closed form of the core library:
        ((A1 & A2) | !(G1 & G2), G1 & G2).

        With ``discharge=True``, the result keeps the terms of the two
        contracts (Incer, PhD thesis 2022, Algorithm 2, without variable
        elimination). When the outputs of one contract feed the inputs of the
        other, each assumption of the receiving contract implied by the
        assumptions and guarantees of the driving one is dropped; under
        feedback, this is done in one direction only, the one that drops more
        assumptions. Then the terms implied by the others are dropped as in
        ``remove_redundant``. Each test is one implication check (nuXmv or
        NuSMV; ``backend`` and ``options`` as for the checks). The result is
        an abstraction of the composition: the closed form refines it, so a
        refinement proved on it holds for the composition.

        With ``eliminate=True``, the connecting variables p are eliminated
        (one contract must drive the other; Booleans, reals, integer
        ranges), and the assumptions name the inputs only: the outputs O of
        the composition are eliminated from them as well (assumption
        projection, Nuzzo et al., MEMOCODE 2014, Theorem 3.3). With saturated
        guarantees Gi = Ai -> Gi and C1 driving C2, the result is

            G' = exists p. (G1 & G2)
            A' = (A1 | !exists p, O. (G1 & G2)) & forall p, O. (G1 & G2 -> A2)

        with the weakest assumptions over the inputs; the composition
        refines it, so a refinement proved on it holds for the composition.
        Without temporal operators it is computed exactly. For GR(1) terms,
        case by case on A1 and dropping the case where C2 cannot meet G2
        (sound), it is A' = A1 & forall p, O. (A1 & G1 -> A2), with G' as
        above where A' holds, computed soundly (Narter, Zhao, Incer, arXiv
        2610.37534, Algorithm 4). The quantifiers are eliminated by
        ``chase_cps.elimination``. The guarantees are then simplified
        where the assumptions hold.
        """
        both = set(self.outputs) & set(other.outputs)
        if both:
            raise ValueError(f"cannot compose {self.name} and {other.name}: "
                             f"{sorted(both)} are outputs of both")
        name = name or f"{self.name}_{other.name}"
        if eliminate:
            if discharge:
                raise ValueError("compose: discharge and eliminate are exclusive")
            return _compose_eliminating(self, other, name)
        if discharge:
            return _compose_terms(self, other, name, backend, **options)
        out = _algebra("composition", self, other, name)
        if self.constants or other.constants:
            _compose_constants(out, self, other)
        return out

    def conjoin(self, other: "Contract", name: str | None = None, discharge: bool = False,
                backend: str = "auto", **options) -> "Contract":
        """Greatest lower bound (both specifications at once):
        (A1 | A2, G1 & G2), with the contracts saturated.

        With ``discharge=True``, the result keeps the terms of the two
        contracts: each guarantee of one contract is guaranteed under the
        assumptions of that contract that the other's do not imply (A1' -> g,
        or g when there are none), and the assumption is A1 | A2, with the
        terms implied by both sides taken out of the disjunction. When the
        assumptions of one contract imply those of the other, the
        disjunction goes away. This is the same contract as the
        conjunction. Then the terms implied by the others are dropped as in
        ``remove_redundant``. Each test is one implication check (nuXmv or
        NuSMV; ``backend`` and ``options`` as for the checks).
        """
        name = name or f"{self.name}_and_{other.name}"
        if discharge:
            return _conjoin_terms(self, other, name, backend, **options)
        return _algebra("conjunction", self, other, name)

    def disjoin(self, other: "Contract", name: str | None = None) -> "Contract":
        """Least upper bound: (A1 & A2, G1 | G2)."""
        return _algebra("disjunction", self, other, name or f"{self.name}_or_{other.name}")

    def merge(self, other: "Contract", name: str | None = None, discharge: bool = False,
              backend: str = "auto", **options) -> "Contract":
        """Merging of two viewpoints of the same component:
        (A1 & A2, (G1 & G2) | !(A1 & A2)).

        With ``discharge=True``, the result keeps the terms of the two
        contracts: (A1 & A2, G1 & G2), whose saturation is the merge, so the
        two are the same contract. Then the terms implied by the others are
        dropped as in ``remove_redundant`` (one implication check each, with
        nuXmv or NuSMV; ``backend`` and ``options`` as for the checks).
        """
        name = name or f"{self.name}_merge_{other.name}"
        if discharge:
            return _merge_terms(self, other, name, backend, **options)
        return _algebra("merging", self, other, name)

    def divide(self, other: "Contract", name: str | None = None, discharge: bool = False,
               backend: str = "auto", eliminate: bool = False, **options) -> "Contract":
        """Largest C such that other || C refines self:
        (A1 & G2, (G1 & A2) | !(A1 & G2)), with the contracts saturated
        (Incer et al., MEMOCODE 2018).

        With ``discharge=True``, the result keeps the terms of the two
        contracts: the assumptions are those of self and, for each guarantee
        g of other, A2 -> g; the guarantees are those of self and the
        assumptions of other. The assumptions of other implied by those of
        self are discharged first: when all of them are, the guarantees of
        other are kept as they are. This is the same contract as the
        quotient. Then the terms implied by the others are dropped as in
        ``remove_redundant``. Each test is one implication check (nuXmv or
        NuSMV; ``backend`` and ``options`` as for the checks).

        With ``eliminate=True``, the variables p shared by the two contracts
        off the interface of the quotient (outputs of both, inputs of both)
        are eliminated, and the assumptions name the inputs only: the outputs
        O of the quotient are eliminated from them as well. With saturated
        guarantees Gi = Ai -> Gi, C1 = self, and C2 = other, the result is

            A' = exists p, O. (A1 & G2)
            G' = forall p. (A1 & G2 -> A2 & G1)

        with the strongest assumptions over the inputs and the weakest
        guarantees; it refines the quotient, so C2 composed with it still
        refines C1. Without temporal operators it is computed exactly. For
        GR(1) terms, G' is
        forall p. (A1 -> A2) & forall p. (A1 & G2 -> G1), the same formula
        without the saturated form, and A' is exists p, O. (A1 & G2) when the
        first conjunct is true, else exists p, O. A1, computed soundly (Narter,
        Zhao, Incer, arXiv 2610.37534). The quantifiers are eliminated by
        ``chase_cps.elimination``. The guarantees are then simplified where
        the assumptions hold.
        """
        name = name or f"{self.name}_div_{other.name}"
        if eliminate:
            if discharge:
                raise ValueError("divide: discharge and eliminate are exclusive")
            return _divide_eliminating(self, other, name)
        if discharge:
            return _divide_terms(self, other, name, backend, **options)
        return _algebra("quotient", self, other, name)

    def separate(self, other: "Contract", name: str | None = None) -> "Contract":
        """Smallest C such that self refines other . C (merging):
        ((A1 & G2) | !(G1 & A2), G1 & A2) (Passerone et al., TECS 2019)."""
        return _algebra("separation", self, other, name or f"{self.name}_sep_{other.name}")

    def imply(self, other: "Contract", name: str | None = None) -> "Contract":
        """Implication self -> other, the adjoint of conjunction: the largest C
        such that C conjoined with self refines other:
        ((A2 & !A1) | (G1 & !G2), G2 | !G1) (Incer et al., arXiv 2309.08875,
        Proposition 6)."""
        return _algebra("implication", self, other, name or f"{self.name}_imply_{other.name}")

    def coimply(self, other: "Contract", name: str | None = None) -> "Contract":
        """Coimplication, the adjoint of disjunction: the smallest C such that
        other refines C disjoined with self:
        (A2 | !A1, (G2 & !G1) | (A1 & !A2)) (Incer et al., arXiv 2309.08875,
        Proposition 7)."""
        return _algebra("coimplication", self, other,
                        name or f"{self.name}_coimply_{other.name}")

    def invert(self, name: str | None = None) -> "Contract":
        """Reciprocal (G, A): the contract seen from its environment; the
        inputs become outputs and the outputs inputs."""
        from ._native import representation as R
        c = self.saturate()
        abstraction = words.Abstraction()
        holder = _parse_contracts([abstraction.contract(c)])
        try:
            result = R.Contract.reciprocal(holder[c.name], name or f"{self.name}_inv")
            holder.results.append(result)
            out = abstraction.restore(Contract.from_pychase(result))
        finally:
            holder.free()
        variables = {**out.inputs, **out.outputs}
        out.inputs = {v: t for v, t in variables.items() if v in self.outputs}
        out.outputs = {v: t for v, t in variables.items() if v not in self.outputs}
        return out

    def assume(self, formula, name: str | None = None) -> "Contract":
        """Adds the assumption b: (b & A, b -> G), the left action of Incer et
        al., arXiv 2309.08875, Section 4, computed as the merging of (b, true)
        with the contract. The result is an abstraction of the contract."""
        b = _single_term(self, formula, assumption=True)
        return _algebra("merging", self, b, name or f"{self.name}_assume")

    def ensure(self, formula, name: str | None = None) -> "Contract":
        """Adds the guarantee b: (b -> A, b & G), the right action of Incer et
        al., arXiv 2309.08875, Section 4, computed as the composition of
        (true, b) with the contract. The result refines the contract."""
        b = _single_term(self, formula, assumption=False)
        if not self.assumptions:        # (true, G) composed with (true, b) is (true, G & b): keep the terms
            return Contract(name or f"{self.name}_ensure", dict(self.inputs), dict(self.outputs),
                            [], list(self.guarantees) + list(b.guarantees))
        return _algebra("composition", self, b, name or f"{self.name}_ensure")


def _single_term(c: Contract, formula, assumption: bool) -> Contract:
    """The contract (b, true) or (true, b) over the variables of c, as
    inputs."""
    f = ltl.parse(formula) if isinstance(formula, str) else formula
    missing = ltl.variables(f) - set(c.variables)
    if missing:
        raise ValueError(f"undeclared variables {sorted(missing)} in {ltl.to_str(f)!r} "
                         f"(contract {c.name})")
    inputs = {v: c.variables[v] for v in sorted(ltl.variables(f))}
    if assumption:
        return Contract(f"{c.name}_b", inputs, {}, [f], [])
    return Contract(f"{c.name}_b", inputs, {}, [], [f])


def _compose_eliminating(c1: Contract, c2: Contract, name: str) -> Contract:
    """Composition eliminating the connecting variables (see Contract.compose)."""
    from . import elimination
    elimination._need_z3("compose(eliminate=True)")
    from .backends.z3 import static
    from .checks import _merge_vars
    other = "compose() and compose(discharge=True) take every contract."
    feeds12 = set(c1.outputs) & set(c2.inputs)
    feeds21 = set(c2.outputs) & set(c1.inputs)
    if feeds12 and feeds21:
        raise elimination.EliminationError(
            f"compose(eliminate=True) cannot eliminate the variables of a feedback: "
            f"{c1.name} gives {sorted(feeds12)} to {c2.name} and takes {sorted(feeds21)} "
            f"from it. It supports two contracts of which one drives the other. {other}")
    # Every term that is not supported, with its contract, before any work.
    refused = []
    for c in (c1, c2):
        for kind, terms in (("assumption", c.assumptions), ("guarantee", c.guarantees)):
            refused += [f"  {c.name}, {kind} {ltl.to_str(t)}: {why}"
                        for t, why in elimination._unsupported(terms, c.variables)]
    if refused:
        raise elimination.EliminationError(
            f"compose(eliminate=True) does not support {len(refused)} "
            f"term{'s' if len(refused) > 1 else ''} of {c1.name} and {c2.name}:\n"
            + "\n".join(refused) + f"\n{elimination.SUPPORTED} {other}")
    c1, c2 = _ranges_joined(c1, c2)
    types = _merge_vars(c1, c2)
    internal = feeds12 | feeds21
    outputs = (set(c1.outputs) | set(c2.outputs)) - internal

    if internal and all(static(t) for c in (c1, c2) for t in c.assumptions + c.guarantees):
        assumptions, guarantees = _compose_closed_form(c1, c2, internal, outputs, types)
    else:
        assumptions, guarantees = _compose_gr1(c1, c2, name, internal, outputs, types)

    keep = {v: t for v, t in types.items() if v not in internal}
    return Contract(name, {v: t for v, t in keep.items() if v not in outputs},
                    {v: t for v, t in keep.items() if v in outputs}, assumptions, guarantees)


def _compose_closed_form(c1: Contract, c2: Contract, internal: set, outputs: set,
                         types: dict) -> tuple[list, list]:
    """The assumptions and the guarantees of a composition of contracts whose
    terms read one step only, exact, with the saturated guarantees
    Gi = Ai -> Gi, C1 the driving contract, and the outputs O of the
    composition eliminated from the assumptions:

        G' = exists p. (G1 & G2)
        A' = (A1 | !exists p, O. (G1 & G2)) & forall p, O. (G1 & G2 -> A2)

    then the guarantees simplified where the assumptions hold, which does not
    change the contract."""
    from . import elimination
    driver, receiver = (c1, c2) if set(c1.outputs) & internal else (c2, c1)
    both = list(c1.saturate().guarantees) + list(c2.saturate().guarantees)
    hidden = internal | outputs
    relaxed = elimination.relax(both, [], internal, types)
    a1 = list(driver.assumptions)
    if set().union(set(), *map(ltl.variables, a1)) & hidden:
        # A1 names p or O: A' = forall p, O. (G1 & G2 -> A1 & A2), the first
        # line of the derivation, from which the formula above follows when
        # A1 is free of them.
        assumptions = elimination.refine(a1 + list(receiver.assumptions), both, hidden, types)
    else:
        excuse = []
        if a1:
            projected = elimination.relax(both, [], hidden, types)
            g = ltl.Unary("!", ltl.conjunction(projected))
            excuse = elimination.simplify_under([ltl.Binary("|", ltl.conjunction(a1), g)], [], types)
        assumptions = excuse + elimination.refine(list(receiver.assumptions), both,
                                                  hidden, types)
    guarantees: list = []
    for g in elimination.simplify_under(relaxed, assumptions, types):
        if g not in guarantees:
            guarantees.append(g)
    return assumptions, guarantees


def _compose_gr1(c1: Contract, c2: Contract, name: str, internal: set, outputs: set,
                 types: dict) -> tuple[list, list]:
    """The assumptions and the guarantees of a composition of GR(1)
    contracts, from the closed form with the saturated guarantees
    Gs = (A1 -> G1) & (A2 -> G2), C1 driving C2, A1 free of p, and the
    outputs O of the composition eliminated from the assumptions:

        A' = (A1 | !exists p, O. Gs) & forall p, O. (Gs -> A2)
           = (A1 & forall p, O. (G1 -> A2)) | (!A1 & forall p, O. (A2 & !G2))
        G' = exists p. Gs

    The second disjunct (C2 cannot meet G2 whatever p and O, with A1 false)
    is dropped, which is sound, and leaves
    A' = A1 & forall p, O. (A1 & G1 -> A2) (Algorithm 4 of the paper),
    without the saturated form. Where A' holds, A1, G1, A2, and G2 hold on
    every trace of Gs, so G' = exists p. (G1 & G2) there. Each quantifier is
    eliminated term by term over GR(1) windows (``chase_cps.elimination``,
    Narter et al., arXiv 2610.37534, Algorithms 1 and 2), which is sound."""
    from . import elimination
    if internal:
        driver, receiver = (c1, c2) if set(c1.outputs) & internal else (c2, c1)
        named = sorted(set().union(set(), *map(ltl.variables, driver.assumptions)) & internal)
        if named:
            raise elimination.EliminationError(
                f"the assumptions of {driver.name} name {named}, which connect it to "
                f"{receiver.name}: compose(eliminate=True) needs them free of these "
                f"variables. compose() and compose(discharge=True) take every contract.")
        # forall p, O. (A1 & G1 -> A2)
        refined = elimination.refine(receiver.assumptions, driver.assumptions + driver.guarantees,
                              internal | outputs, types)
        left = sorted(set().union(set(), *map(ltl.variables, refined)) & (internal | outputs))
        if left:
            raise elimination.EliminationError(f"cannot eliminate {left} from the assumptions "
                                        f"of {receiver.name}")
        lost = elimination._unsatisfiable(refined)
        if lost:
            warnings.warn(
                f"{name}: the assumptions of {receiver.name} could not be written without "
                f"{sorted(internal | outputs)}, and the composition assumes "
                f"{' & '.join(ltl.to_str(t) for t in lost)}: no environment meets them. "
                f"The elimination reads each term over a window of a few steps, which is "
                f"not always enough; compose(discharge=True) keeps the terms.", stacklevel=4)
        assumptions = list(driver.assumptions) + refined
    else:
        assumptions = list(c1.assumptions) + list(c2.assumptions)

    # exists p. (G1 & G2): the guarantees of the two contracts relaxed
    # together (each window has the invariants of both).
    both = list(c1.guarantees) + list(c2.guarantees)
    relaxed = [g for g in elimination.relax(both, both, internal, types)
               if not ltl.variables(g) & internal]
    # The guarantees simplified where the assumptions hold, which does not
    # change the contract.
    guarantees: list = []
    for g in elimination.simplify_under(relaxed, assumptions, types):
        if g not in guarantees:
            guarantees.append(g)
    return assumptions, guarantees

def _compose_terms(c1: Contract, c2: Contract, name: str, backend: str,
                   **options) -> Contract:
    """Composition keeping the terms (see Contract.compose)."""
    from .checks import VALID, _merge_vars, remove_redundant
    from .logic import _Implications
    c1, c2 = _ranges_joined(c1, c2)
    variables = _merge_vars(c1, c2)

    def not_implied(terms, context):
        # The terms not implied by the context (RefineWithSupport). Each
        # check uses the terms of the context that share variables with the
        # term, when the context is satisfiable (see logic._Implications).
        check = _Implications(context, variables, backend, **options)
        return [t for t in terms if check(context, t).status != VALID]

    # The guarantees of one contract simplify the assumptions of the other
    # in one direction only: in both directions at once the result can be
    # wrong (Incer, thesis, Example 7.3.2). The direction follows the
    # connections; under feedback, either direction is correct (Prop. 7.3.1
    # does not depend on the connections), and the one that discharges more
    # assumptions is kept.
    feeds12 = bool(set(c1.outputs) & set(c2.inputs))
    feeds21 = bool(set(c2.outputs) & set(c1.inputs))
    a1, a2 = list(c1.assumptions), list(c2.assumptions)
    if feeds12 and not feeds21:
        assumptions = a1 + not_implied(a2, a1 + list(c1.guarantees))
    elif feeds21 and not feeds12:
        assumptions = not_implied(a1, a2 + list(c2.guarantees)) + a2
    elif feeds12 and feeds21:
        kept2 = not_implied(a2, a1 + list(c1.guarantees))
        kept1 = not_implied(a1, a2 + list(c2.guarantees))
        if len(a2) - len(kept2) >= len(a1) - len(kept1):
            assumptions = a1 + kept2
        else:
            assumptions = kept1 + a2
    else:
        assumptions = a1 + a2
    outputs = {**c1.outputs, **c2.outputs}
    inputs = {v: t for v, t in {**c1.inputs, **c2.inputs}.items() if v not in outputs}
    c = Contract(name, inputs, outputs, assumptions, list(c1.guarantees) + list(c2.guarantees))
    return remove_redundant(c, backend, **options).contract


def _merge_terms(c1: Contract, c2: Contract, name: str, backend: str,
                 **options) -> Contract:
    """Merging keeping the terms (see Contract.merge)."""
    from .checks import _merge_vars, remove_redundant
    c1, c2 = _ranges_joined(c1, c2)
    variables = _merge_vars(c1, c2)
    outputs = _outputs("merging", c1, c2)
    c = Contract(name, {v: t for v, t in variables.items() if v not in outputs},
                 {v: t for v, t in variables.items() if v in outputs},
                 list(c1.assumptions) + list(c2.assumptions),
                 list(c1.guarantees) + list(c2.guarantees))
    return remove_redundant(c, backend, **options).contract


def _divide_eliminating(c1: Contract, c2: Contract, name: str) -> Contract:
    """The quotient c1 / c2 eliminating the variables off its interface (see
    Contract.divide)."""
    from . import elimination
    elimination._need_z3("divide(eliminate=True)")
    from .backends.z3 import static
    from .checks import _merge_vars
    refused = []
    for c in (c1, c2):
        for kind, terms in (("assumption", c.assumptions), ("guarantee", c.guarantees)):
            refused += [f"  {c.name}, {kind} {ltl.to_str(t)}: {why}"
                        for t, why in elimination._unsupported(terms, c.variables)]
    if refused:
        raise elimination.EliminationError(
            f"divide(eliminate=True) does not support {len(refused)} "
            f"term{'s' if len(refused) > 1 else ''} of {c1.name} and {c2.name}:\n"
            + "\n".join(refused) + f"\n{elimination.SUPPORTED} divide() and "
            f"divide(discharge=True) take every contract.")
    c1, c2 = _ranges_joined(c1, c2)
    types = _merge_vars(c1, c2)
    hidden = (set(c1.outputs) & set(c2.outputs)) | (set(c1.inputs) & set(c2.inputs))
    outputs = _outputs("quotient", c1, c2)
    if all(static(t) for c in (c1, c2) for t in c.assumptions + c.guarantees):
        assumptions, guarantees = _divide_closed_form(c1, c2, hidden, outputs, types)
    else:
        assumptions, guarantees = _divide_gr1(c1, c2, hidden, outputs, types)
    keep = {v: t for v, t in types.items() if v not in hidden}
    return Contract(name, {v: t for v, t in keep.items() if v not in outputs},
                    {v: t for v, t in keep.items() if v in outputs}, assumptions, guarantees)


def _divide_closed_form(c1: Contract, c2: Contract, hidden: set, outputs: set,
                        types: dict) -> tuple[list, list]:
    """The quotient of contracts whose terms read one step only, exact, with
    the saturated guarantees Gi = Ai -> Gi and the outputs O of the quotient
    eliminated from the assumptions:

        A' = exists p, O. (A1 & G2)
        G' = forall p. (A1 & G2 -> A2 & G1)

    then the guarantees simplified where the assumptions hold."""
    from . import elimination
    a1, a2 = list(c1.assumptions), list(c2.assumptions)
    g1, g2 = list(c1.saturate().guarantees), list(c2.saturate().guarantees)
    assumptions = elimination.relax(a1 + g2, [], hidden | outputs, types)
    guarantees = elimination.refine(a2 + g1, a1 + g2, hidden, types)
    return assumptions, _distinct(elimination.simplify_under(guarantees, assumptions, types))


def _divide_gr1(c1: Contract, c2: Contract, hidden: set, outputs: set, types: dict
                ) -> tuple[list, list]:
    """The quotient of GR(1) contracts, from the closed form with the
    saturated guarantees: G' = forall p. (A1 & (A2 -> G2) -> A2 & G1) is

        forall p. (A1 -> A2) & forall p. (A1 & G2 -> G1)

    without the saturated form, which is not GR(1). A' = exists p.
    (A1 & (A2 -> G2)), with the outputs O of the quotient eliminated as
    well, is exists p, O. (A1 & G2) when A1 -> A2 for every p, else it
    implies exists p, O. A1, which is taken (sound; Algorithm 5 of the
    paper). Each quantifier is eliminated term by term over GR(1) windows
    (``chase_cps.elimination``, Narter et al., arXiv 2610.37534), which is
    sound."""
    from . import elimination
    a1, g1 = list(c1.assumptions), list(c1.guarantees)
    a2, g2 = list(c2.assumptions), list(c2.guarantees)
    need = elimination.refine(a2, a1, hidden, types)          # forall p. (A1 -> A2)
    give = elimination.refine(g1, a1 + g2, hidden, types)     # forall p. (A1 & G2 -> G1)
    left = sorted(set().union(set(), *map(ltl.variables, need + give)) & hidden)
    if left:
        raise elimination.EliminationError(f"cannot eliminate {left} from the guarantees of the "
                                    f"quotient of {c1.name} by {c2.name}")
    if need:            # A1 -> A2 is not shown for every p
        assumptions = elimination.relax(a1, [], hidden | outputs, types)
    else:
        assumptions = elimination.relax(g2, a1, hidden | outputs, types)
    assumptions = [a for a in assumptions if not ltl.variables(a) & (hidden | outputs)]
    return assumptions, _distinct(elimination.simplify_under(need + give, assumptions, types))


def _distinct(terms: list) -> list:
    out: list = []
    for t in terms:
        if t not in out:
            out.append(t)
    return out


def _divide_terms(c1: Contract, c2: Contract, name: str, backend: str,
                  **options) -> Contract:
    """The quotient c1 / c2 keeping the terms (see Contract.divide)."""
    from .checks import VALID, _merge_vars, remove_redundant
    from .logic import _Implications
    c1, c2 = _ranges_joined(c1, c2)
    variables = _merge_vars(c1, c2)
    outputs = _outputs("quotient", c1, c2)
    # Under A1, A2 is the conjunction of its terms that A1 does not imply,
    # so A1 & (A2 -> G2) is A1 & (A2' -> G2).
    context = list(c1.assumptions)
    check = _Implications(context, variables, backend, **options)
    left = [a for a in c2.assumptions if check(context, a).status != VALID]
    if left:
        premise = ltl.conjunction(left)
        given = [ltl.Binary("->", premise, g) for g in c2.guarantees]
    else:
        given = list(c2.guarantees)
    c = Contract(name, {v: t for v, t in variables.items() if v not in outputs},
                 {v: t for v, t in variables.items() if v in outputs},
                 list(c1.assumptions) + given,
                 list(c1.guarantees) + list(c2.assumptions))
    return remove_redundant(c, backend, **options).contract


def _conjoin_terms(c1: Contract, c2: Contract, name: str, backend: str,
                   **options) -> Contract:
    """The conjunction keeping the terms (see Contract.conjoin)."""
    from .checks import VALID, _merge_vars, remove_redundant
    from .logic import _Implications
    c1, c2 = _ranges_joined(c1, c2)
    variables = _merge_vars(c1, c2)
    outputs = _outputs("conjunction", c1, c2)
    a1, a2 = list(c1.assumptions), list(c2.assumptions)

    def split(terms, context):
        # the terms implied by the context, and the others
        check = _Implications(context, variables, backend, **options)
        implied = [t for t in terms if check(context, t).status == VALID]
        return implied, [t for t in terms if not any(t is i for i in implied)]
    # Under A1 | A2, A1 is the conjunction of its terms that A2 does not
    # imply (when A2 holds, the others hold too), and the same for A2.
    both1, left1 = split(a1, a2)
    both2, left2 = split(a2, a1)

    def under(premise, guarantees):
        if not premise:
            return list(guarantees)
        p = ltl.conjunction(premise)
        return [ltl.Binary("->", p, g) for g in guarantees]
    assumptions = both1 + both2
    if left1 and left2:
        assumptions.append(ltl.Binary("|", ltl.conjunction(left1), ltl.conjunction(left2)))
    elif not left2:          # A1 implies A2: A1 | A2 is A2
        assumptions = a2
    else:                    # A2 implies A1
        assumptions = a1
    c = Contract(name, {v: t for v, t in variables.items() if v not in outputs},
                 {v: t for v, t in variables.items() if v in outputs},
                 assumptions, under(left1, c1.guarantees) + under(left2, c2.guarantees))
    return remove_redundant(c, backend, **options).contract


def _outputs(operation: str, c1: Contract, c2: Contract) -> set[str]:
    if operation == "quotient":
        # The quotient controls the outputs of c1 not provided by c2 and the
        # inputs of c2 not provided by the environment of c1 (as in Pacti).
        return (set(c1.outputs) - set(c2.outputs)) | (set(c2.inputs) - set(c1.inputs))
    # A variable that is an output of one operand stays an output.
    return set(c1.outputs) | set(c2.outputs)


class _Holder:
    """Keeps the pychase System alive while its contracts are in use.
    free() frees the system and the results of the operations (the
    contracts made from the contracts of the system)."""

    def __init__(self, system, contracts):
        self.system = system
        self.contracts = contracts
        self.results = []

    def __getitem__(self, name):
        return self.contracts[name]

    def free(self) -> None:
        from ._native import utilities
        objects = self.results + [self.system]
        self.contracts, self.results, self.system = {}, [], None
        for obj in objects:
            utilities.destroy(obj)


@contextlib.contextmanager
def _no_info():
    """The INFO lines that the parser of CHASE writes on the standard output
    ("Parsing the system: ...") thrown away; kept with CHASE_VERBOSE=1."""
    if os.environ.get("CHASE_VERBOSE"):
        yield
        return
    sys.stdout.flush()
    saved = os.dup(1)
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 1)
    try:
        yield
    finally:
        os.dup2(saved, 1)
        os.close(saved)
        os.close(null)


def _parse_contracts(contracts: Iterable[Contract]) -> _Holder:
    """The contracts parsed by the core library, found by their names. A
    contract whose name the language does not take (a dot or a space, given
    in Python) is written under one it takes; a variable it does not take
    is said here, before the parser fails on the text."""
    from ._native import pychase_logicsLang
    contracts = list(contracts)
    taken = {c.name for c in contracts} | {v for c in contracts for v in c.variables}
    written, own = [], {}
    for c in contracts:
        bad = sorted(v for v in c.variables if not _is_name(v))
        if bad:
            raise ValueError(f"{_bad_name(bad[0])} (a variable of contract {c.name!r})")
        if not _is_name(c.name):
            n = re.sub(r"\W", "_", c.name)
            n = n if n[:1].isalpha() and n not in RESERVED else "C_" + n
            while n in taken:
                n += "_"
            taken.add(n)
            own[n] = c.name
            c = copy.copy(c)
            c.name = n
        written.append(c)
    text = to_spec(written)
    fd, path = tempfile.mkstemp(suffix=".ltl", prefix="chase_cps_")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        builder = pychase_logicsLang.LogicsSpecsBuilder()
        with _no_info():
            system = builder.parseSpecificationFile(path)
    finally:
        os.unlink(path)
    found = {}
    for c in system.getContractsSet():
        n = c.getName().getString()
        found[own.get(n, n)] = c
    return _Holder(system, found)


def _parse_file(path: str, name: str):
    """The system of a specification file. The parser writes its syntax
    errors (line:column and the token) on the standard error: they are given
    in the message of the exception, with the file called name."""
    from ._native import pychase_logicsLang
    sys.stderr.flush()
    with tempfile.TemporaryFile(mode="w+") as err:
        saved = os.dup(2)
        os.dup2(err.fileno(), 2)
        failure = None
        try:
            with _no_info():
                system = pychase_logicsLang.LogicsSpecsBuilder().parseSpecificationFile(path)
        except RuntimeError as e:
            failure = e
        finally:
            os.dup2(saved, 2)
            os.close(saved)
        err.seek(0)
        lines = err.read().splitlines()
    syntax = [line for line in lines if line.startswith("line ")]
    other = [line.replace(path, name) for line in lines
             if line not in syntax or failure is None]
    if other:
        sys.stderr.write("\n".join(other) + "\n")
    if failure is not None:
        message = str(failure).replace(path, name)
        if syntax:
            message = message.rstrip(".") + ": " + "; ".join(syntax)
        else:
            message = _where_undeclared(path, message)
        raise RuntimeError(message) from None
    return system


def _where_undeclared(path: str, message: str) -> str:
    """The message of the parser for a name it does not know, with the
    contract and the line (line:column, as for a syntax error) where the
    name is first used."""
    m = re.match(r"\s*(\w+?) ?is not declared in the current scope", message)
    if not m:
        return message
    word = re.compile(r"(?<![\w'])" + re.escape(m.group(1)) + r"(?!\w)")
    contract = None
    with open(path, encoding="utf-8", errors="replace") as f:
        for number, line in enumerate(f, 1):
            code = line.split("#", 1)[0]
            head = re.match(r"\s*CONTRACT\s+(\w+)", code)
            if head:
                contract = head.group(1)
                continue
            if re.match(r"\s*(input|output)?\s*(boolean|integer|real|word)", code):
                continue                # a declaration
            hit = word.search(code)
            if hit:
                where = f"contract {contract}, " if contract else ""
                return (f"{where}line {number}:{hit.start()}: {m.group(1)} is not declared "
                        "in the current scope")
    return message


def load_dsl(path: str | os.PathLike, name: str | None = None) -> Contract:
    """The contract of a problem written in the domain-specific language of
    CHASE (dsl_tool: components, connections, and patterns of requirements),
    with the formulas the patterns give. The architecture, a graph, is left
    out. The contract is named ``name``, or after the file."""
    if not os.path.isfile(path):
        raise FileNotFoundError(f"no such file: {os.fspath(path)}")
    from ._native import _load
    builder = _load("pychase_DSL").DSLSpecsBuilder()
    builder.parseSpecificationFile(os.fspath(path))
    c = Contract.from_pychase(builder.getContract(), stable=True)
    c.name = name or os.path.splitext(os.path.basename(os.fspath(path)))[0]
    return c


def load_spec(path: str | os.PathLike, _name: str | None = None, period=None) -> dict[str, Contract]:
    """The contracts of a specification file in the logics language of CHASE,
    by name. With ``period`` (seconds between two steps), the intervals may
    be written with times: G[0s,2s], F[0ms,500ms] (chase_cps.sampled.in_steps)."""
    if not os.path.isfile(path):
        raise FileNotFoundError(f"no such file: {os.fspath(path)}")
    from . import sampled
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if sampled.has_times(text):           # the times in steps, in a copy (the lines stay)
        try:
            text = sampled.in_steps(text, period)
        except sampled.SampledError as e:
            raise ValueError(f"{os.path.basename(os.fspath(path))}: {e}") from None
        with tempfile.TemporaryDirectory() as tmp:
            copy = os.path.join(tmp, os.path.basename(os.fspath(path)))
            with open(copy, "w", encoding="utf-8") as f:
                f.write(text)
            return load_spec(copy, _name or os.fspath(path))
    from ._native import utilities
    system = _parse_file(os.fspath(path), _name or os.fspath(path))
    try:
        contracts = {c.getName().getString(): c for c in system.getContractsSet()}
        shared = list(system.getDeclarationsSet())
        out = {}
        for name in sorted(contracts):
            try:
                c = Contract.from_pychase(contracts[name], shared)
            except ValueError as e:              # which contract, in the message
                raise ValueError(f"contract {name}: {e}") from None
            # keep the shared declarations the contract uses
            used = ltl.variables(ltl.conjunction(c.assumptions + c.guarantees))
            local = {d.getName().getString() for d in contracts[name].declarations}
            c.inputs = {v: t for v, t in c.inputs.items() if v in used or v in local}
            c.outputs = {v: t for v, t in c.outputs.items() if v in used or v in local}
            out[name] = c
    finally:
        utilities.destroy(system)
    for c in out.values():
        _warn_outside_ranges(c, _name or os.fspath(path))
    return out


def _warn_outside_ranges(c: Contract, source: str) -> None:
    """Warns when an integer variable is compared with a constant outside its
    range: the comparison then has the same value at every step, which is
    rarely meant (e.g. a range left out, 0..16 by default)."""
    found = {}

    def walk(node):
        if isinstance(node, ltl.Binary):
            if node.op in ltl.RELATIONS:
                for v, k in ((node.left, node.right), (node.right, node.left)):
                    if isinstance(v, ltl.Var) and isinstance(k, ltl.Num):
                        t = c.variables.get(v.name)
                        if isinstance(t, tuple) and not t[0] <= k.value <= t[1]:
                            found.setdefault((v.name, t), set()).add(k.value)
            walk(node.left)
            walk(node.right)
        elif isinstance(node, ltl.Unary):
            walk(node.arg)

    for f in c.assumptions + c.guarantees:
        walk(f)
    for (v, (lo, hi)), constants in sorted(found.items()):
        default = " (the range of an integer declared without one)" if (lo, hi) == (0, 16) \
            else ""
        warnings.warn(f"{source}, contract {c.name}: {v} is compared with "
                      f"{', '.join(str(k) for k in sorted(constants))}, outside its range "
                      f"{lo}..{hi}{default}", stacklevel=3)


def parse_spec(text: str) -> dict[str, Contract]:
    """Like ``load_spec``, from the text of the specification."""
    fd, path = tempfile.mkstemp(suffix=".ltl", prefix="chase_cps_")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        return load_spec(path, "the specification")
    finally:
        os.unlink(path)


def to_spec(contracts: Iterable[Contract], name: str = "chase_cps") -> str:
    """A specification in the logics language of CHASE with the contracts."""
    return f"NAME: {name};\n\n" + "\n".join(c.to_logics() for c in contracts)


def _ranges_joined(*contracts: Contract) -> list[Contract]:
    """The contracts, a variable they share as integers of different ranges
    made one integer of the union of the ranges: in a contract, the range it
    had becomes a term, an assumption where the variable is an input (what
    the part expects), a guarantee where it is an output (what it promises).
    So a port of 0..100 may feed one of 0..9, and the checks say whether the
    values fit. Other types that differ stay an error."""
    seen: dict = {}
    for c in contracts:
        for v, t in c.variables.items():
            seen.setdefault(v, set()).add(t)
    wide = {v: (min(t[0] for t in ts), max(t[1] for t in ts)) for v, ts in seen.items()
            if len(ts) > 1 and all(isinstance(t, tuple) for t in ts)}
    if not wide:
        return list(contracts)
    out = []
    for c in contracts:
        ins, outs, more = dict(c.inputs), dict(c.outputs), ([], [])
        for v, u in wide.items():
            for side, terms in ((ins, more[0]), (outs, more[1])):
                t = side.get(v)
                if t is not None and t != u:
                    side[v] = u
                    terms.append(ltl.parse(f"G ({v} >= {t[0]} & {v} <= {t[1]})"))
        if more[0] or more[1]:
            c = replace(c, inputs=ins, outputs=outs, assumptions=list(c.assumptions) + more[0],
                        guarantees=list(c.guarantees) + more[1],
                        parametric=c.parametric and (list(c.parametric[0]) + more[0],
                                                     list(c.parametric[1]) + more[1]))
        out.append(c)
    return out


def _algebra(operation: str, c1: Contract, c2: Contract, name: str) -> Contract:
    from ._native import representation as R
    c1, c2 = _ranges_joined(c1, c2)
    # The operations of the core library are defined on saturated contracts.
    c1 = c1.saturate()
    c2 = c2.saturate(c2.name + "_2" if c1.name == c2.name else None)
    if operation == "composition":     # a composition again: its A is X | !G
        c1, c2 = _lean(c1), _lean(c2)
    # Variables with the same name are the same variable (connected ports).
    for v in set(c1.variables) & set(c2.variables):
        if c1.variables[v] != c2.variables[v]:
            raise ValueError(f"variable {v} has type {c1.variables[v]} in {c1.name} "
                             f"and {c2.variables[v]} in {c2.name}")
    fn = getattr(R.Contract, operation, None)
    if fn is None:
        raise NotImplementedError(f"the CHASE core library does not provide {operation}")
    # The relations over words go to the core library as Boolean variables.
    abstraction = words.Abstraction()
    a1, a2 = abstraction.contract(c1), abstraction.contract(c2)
    shared = {v: v for v in set(a1.variables) & set(a2.variables)}
    holder = _parse_contracts([a1, a2])
    try:
        p1, p2 = holder[c1.name], holder[c2.name]
        if operation == "quotient":
            result = fn(p1, p2, shared, name, False)
        else:
            result = fn(p1, p2, shared, name)
        holder.results.append(result)
        out = abstraction.restore(Contract.from_pychase(result))
    finally:
        holder.free()
    outputs = _outputs(operation, c1, c2)
    variables = {**out.inputs, **out.outputs}
    out.inputs = {v: t for v, t in variables.items() if v not in outputs}
    out.outputs = {v: t for v, t in variables.items() if v in outputs}
    return out


def _lean(c: Contract) -> Contract:
    """A saturated contract whose assumption is X | !G, as the composition
    of the core library writes it, with X as its assumption: composed with
    C3, ((X | !G) & A3) | !(G & G3) is (X & A3) | !(G & G3), since !G
    implies !(G & G3). Without it, the assumptions of folded compositions
    grow with the square of their number."""
    if not c.assumptions:
        return c
    g = c.guarantee
    ds = _disjuncts(c.assumption)
    rest = [d for d in ds if d != ltl.Unary("!", g)]
    if len(rest) == len(ds):
        return c
    a = ltl.disjunction(rest) if rest else ltl.Const(False)
    return Contract(c.name, dict(c.inputs), dict(c.outputs), [a], list(c.guarantees))


# Provenance ------------------------------------------------------------------

def _recorded(method, operation: str, binary: bool):
    """The method, with its result remembering how it was computed."""
    import functools

    @functools.wraps(method)
    def run(self, *args, **kwargs):
        result = method(self, *args, **kwargs)
        if isinstance(result, Contract) and result is not self:
            operands = (self, args[0]) if binary and args else (self,)
            result.origin = (operation, operands)
        return result
    return run


for _method, _operation, _binary in (
        ("compose", "composition", True), ("conjoin", "conjunction", True),
        ("disjoin", "disjunction", True), ("merge", "merging", True),
        ("divide", "quotient", True), ("separate", "separation", True),
        ("imply", "implication", True), ("coimply", "coimplication", True),
        ("invert", "reciprocal", False), ("saturate", "saturation", False),
        ("simplify", "simplification", False)):
    setattr(Contract, _method, _recorded(getattr(Contract, _method), _operation, _binary))


def _context_key(context) -> str | None:
    if context is None:
        return None
    items = [context] if isinstance(context, (str, ltl.Node)) else list(context)
    return json.dumps(sorted(ltl.to_str(ltl.parse(f) if isinstance(f, str) else f) for f in items))


_checking = contextvars.ContextVar("chase_checking", default=0)


def _remembered(check: str, other: str | None = None):
    """The check function, with its result kept on the contract it checks
    (its first argument), with what the contract said then: the check of a
    contract is drawn on it until the contract changes. ``other`` names the
    argument that is the other contract (refines: the abstract one)."""
    import functools
    import inspect

    def wrap(f):
        names = list(inspect.signature(f).parameters)

        @functools.wraps(f)
        def run(*args, **kwargs):
            # only the check called is kept, not the checks it calls (verify
            # calls is_compatible and is_consistent when A & G is unsat)
            token = _checking.set(_checking.get() + 1)
            try:
                result = f(*args, **kwargs)
            finally:
                _checking.reset(token)
            if _checking.get():
                return result
            given = dict(zip(names, args), **kwargs)
            c = given.get(names[0])
            if isinstance(c, Contract):
                o = given.get(other) if other else None
                ctx = given.get("context")
                c.results[(check, id(o) if o is not None else None, _context_key(ctx))] = (
                    c.says(), o, o.says() if isinstance(o, Contract) else None, result)
            return result
        return run
    return wrap


def _repr_html_(self) -> str:
    """The diagram of the contract, in Jupyter (chase_cps.viz)."""
    from .viz import notebook
    return notebook(self)


Contract._repr_html_ = _repr_html_
