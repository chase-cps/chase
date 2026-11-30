"""Command line of the chase_cps package.

    chase-cps doctor              the CHASE library and the back ends found, and
                                  how to install the missing ones
    chase-cps install TOOL        install nuxmv, nusmv, or slugs in ~/.chase
    chase-cps check FILE [...]    check the contracts of a specification

``python -m chase_cps`` runs the same commands.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import sys
import tempfile
from typing import Optional
import textwrap

from . import __version__, checks, gr1, ltl, models, tools
from .backends import ADAPTERS
from .contract import Contract, load_spec
from .queries import REALIZABLE, SAT, VALID

# What each back end is needed for.
NEEDED_FOR = {
    "nuxmv": "refines, verify, is_consistent, is_compatible, implies, is_satisfiable, "
             "is_implementation, is_environment, is_receptive, remove_redundant",
    "nusmv": "the same checks, where nuXmv cannot be used",
    "slugs": "is_realizable and synthesize (GR(1) realizability and synthesis), "
             "is_well_separated, is_vacuous",
    "z3": "the checks of formulas over a bounded number of steps (static contracts, signal "
          "temporal logic), minimize and maximize, and the real variables of the other checks",
    "yosys": "Model.from_rtl and the RTL files of view and check (Verilog, SystemVerilog)",
    "esbmc": "is_implementation of a C function (CFunction)",
    "cbmc": "the same, where ESBMC is not installed",
}

# The back ends by domain: (title, back ends, optional).
DOMAINS = [
    ("Contracts and LTL (one of the two)", ["nuxmv", "nusmv"], False),
    ("GR(1) synthesis", ["slugs"], False),
    ("Static contracts, signal temporal logic, optimization", ["z3"], True),
    ("Hardware: RTL", ["yosys"], True),
    ("C programs", ["esbmc", "cbmc"], True),
]


def _location(name: str) -> str | None:
    if name == "yosys":
        from .rtl import yosys
        found = yosys()
        return " ".join(found) if found else None
    adapter = ADAPTERS[name]
    if not adapter.available():
        return None
    if not hasattr(adapter, "binary"):          # a Python package (z3)
        import importlib
        module = importlib.import_module(adapter.name)
        return f"the Python package, version {module.get_version_string()}"
    found = adapter.binary()
    return found[0] if isinstance(found, tuple) else found


def _how_to_install(name: str) -> str:
    if name == "z3":
        return "pip install chase-cps[z3]"
    if name == "yosys":
        return "pip install chase-cps[rtl]"
    if tools.installable(name):
        flag = " --accept-license" if name == "nuxmv" else ""
        note = " (academic and non-commercial use only)" if name == "nuxmv" else ""
        return f"chase-cps install {name}{flag}{note}"
    return tools.guideline(name)


# doctor ----------------------------------------------------------------------

def doctor(args=None) -> int:
    print(f"chase-cps {__version__}, Python {platform.python_version()}, "
          f"{platform.system()} {platform.machine()}")
    ok = True
    try:
        from . import _native
        print(f"CHASE library: found ({_native.pychase.__file__})")
    except ImportError as e:
        ok = False
        print(f"CHASE library: not found ({e})")

    missing = []
    for title, names, optional in DOMAINS:
        print(f"\n{title}{' (optional)' if optional else ''}:")
        found = {n: _location(n) for n in names}
        for name, where in found.items():
            print(f"  {name:6} {'found ' + where if where else 'not found'}")
            print(f"         needed for {NEEDED_FOR[name]}")
        if not any(found.values()):
            (print(f"  to install: {_how_to_install(names[0])}") if optional
             else missing.append(names[0]))

    model_checker = any(_location(n) for n in ("nuxmv", "nusmv"))
    if missing:
        print("\nTo install the missing back ends:")
        for name in missing:
            print(f"  {name}: {_how_to_install(name)}")
    if not model_checker:
        print("\nThe checks on contracts need nuXmv (or NuSMV where nuXmv cannot be used).")
    return 0 if ok and model_checker else 1


# install ---------------------------------------------------------------------

def install(args) -> int:
    try:
        tools.install(args.tool, accept_license=args.accept_license)
    except tools.InstallError as e:
        print(f"chase-cps install {args.tool}: {e}", file=sys.stderr)
        return 1
    return 0


# check -----------------------------------------------------------------------

def _read(path: str, period=None) -> dict[str, Contract]:
    """The contracts of a specification (logics language), of a JSON file
    (one contract, a list of contracts, or {"contracts": [...]}), or of a
    SystemVerilog file (.sv, .sva: its assumptions and assertions). With
    ``period``, the intervals of the logics language may be written with
    times (G[0s,2s])."""
    if not os.path.isfile(path):
        raise ValueError(f"no such file: {path}")
    ext = os.path.splitext(path)[1].lower()
    if ext == ".json":
        with open(path) as f:
            data = json.load(f)
        name = os.path.basename(path)
        if isinstance(data, dict) and isinstance(data.get("contracts"), dict) and "file" in data:
            raise ValueError(f"{name} keeps the results of the checks of {data['file']} "
                             f"(chase-cps view --check): open {data['file']}")
        if isinstance(data, dict) and isinstance(data.get("requirements"), list) and \
                any(isinstance(r, dict) and "fulltext" in r for r in data["requirements"]):
            raise ValueError(f"{name} holds requirements of FRET (their text and their "
                             "temporal logic), not contracts: CHASE does not read FRET files")
        if isinstance(data, dict):
            data = data.get("contracts", [data])
        keys =("inputs", "outputs", "assumptions", "guarantees")
        if not isinstance(data, list) or not data or not all(
                isinstance(d, dict) and any(k in d for k in keys) for d in data):
            raise ValueError(f"{name} is not a contract: a JSON contract has inputs, outputs, "
                             "assumptions, and guarantees (a file may have one contract, a list "
                             'of them, or {"contracts": [...]})')
        contracts = [Contract.from_dict(d) for d in data]
        return {c.name: c for c in contracts}
    if ext in (".sv", ".sva", ".svh"):
        return _read_sva(path)
    if ext == ".c":                   # the functions, with their clauses of ESBMC or CBMC
        from .cspec import load_c
        return {name: c for name, (c, _) in load_c(path).items()}
    if ext == ".smv":                 # the module main, with its specifications
        from . import smvspec
        if smvspec.has_specs(path):
            return {name: c for name, (c, _) in smvspec.load_smv(path).items()}
    if ext in (".smv", ".v", ".vhd", ".py", ".h"):
        raise ValueError(f"{os.path.basename(path)} is not a specification: CHASE reads contracts "
                         "from .ltl (the logics language), .json, .sv, .c files (the clauses "
                         "of ESBMC, CBMC, or ACSL), and .smv files with LTLSPEC or INVARSPEC; a "
                         "model (.smv, RTL, a C function FILE.c:FUNCTION) is "
                         "drawn as the implementation of a contract (--implementation MODEL "
                         "CONTRACT)")
    return load_spec(path, period=period)


def _place(text: str, word: str) -> Optional[tuple[int, int]]:
    """The line (from 1) and column (from 0) where word first appears."""
    pattern = re.compile(r"(?<![\w$])" + re.escape(word) + r"(?!\w)")
    for number, line in enumerate(text.splitlines(), 1):
        m = pattern.search(line.split("//", 1)[0])
        if m:
            return number, m.start()
    return None


_TOKEN = re.compile(r"[A-Za-z_$][\w$]*|\d+'?\w*|&&|\|\||[^\s\w]")


def _statement_line(text: str, statement: str) -> Optional[int]:
    """The line (from 1) where the tokens of statement appear in text; of
    several places, one not read as a statement of its own (whose first word
    is not assert, assume, or cover)."""
    tokens = [(m.group(0), n) for n, line in enumerate(text.splitlines(), 1)
              for m in _TOKEN.finditer(line.split("//", 1)[0])]
    want = _TOKEN.findall(statement)
    if not want:
        return None
    found = [i for i in range(len(tokens) - len(want) + 1)
             if [t for t, _ in tokens[i:i + len(want)]] == want]
    if not found:
        return None
    alone = [i for i in found if i == 0 or tokens[i - 1][0] not in ("assert", "assume", "cover")]
    return tokens[(alone or found)[0]][1]


def _read_sva(path: str) -> dict[str, Contract]:
    """The contract of a SystemVerilog file. A signal whose direction is not
    known is placed in the file; a statement that is not read is said on the
    standard error, with its line, as a warning."""
    from .sva import SVAError, parse_sva
    with open(path, encoding="utf-8") as f:
        text = f.read()
    try:
        reading = parse_sva(text)
    except SVAError as e:
        m = re.search(r"\['([\w.$]+)'", str(e))
        where = _place(text, m.group(1)) if m else None
        raise ValueError(f"line {where[0]}:{where[1]}: {e}" if where else str(e)) from None
    for k in reading.skipped:
        where = _statement_line(text, k.text)
        line = f"line {where}: " if where else ""
        print(f"warning: {line}not read ({k.reason}): {k.text}", file=sys.stderr)
    c = reading.contract
    return {c.name: c}


def _contract(expression: str, contracts: dict[str, Contract]) -> Contract:
    """A contract name, or names joined by + for their composition."""
    names = expression.split("+")
    for n in names:
        if n not in contracts:
            raise ValueError(f"no contract {n!r}; the contracts are {', '.join(contracts)}")
    result = contracts[names[0]]
    for n in names[1:]:
        result = result.compose(contracts[n])
    if len(names) > 1:
        result.name = expression.replace("+", "_")
    return result


def _checks(args, contracts):
    """(kind, label, function) for each check asked, in order."""
    out = []
    every = args.contracts or list(contracts)
    if all(x is None for x in (args.verify, args.compatible, args.consistent)) and not (
            args.refines or args.implementation or args.environment or args.receptive
            or args.realizable or args.synthesize or args.well_separated or args.vacuous):
        args.verify = []
    # --verify, --compat, --consist: the contracts named, else those of
    # --contracts, else all
    named = {k: (getattr(args, k) or every) if getattr(args, k) is not None else []
             for k in ("verify", "compatible", "consistent")}
    options = {"timeout": args.timeout}
    game = dict(options)   # slugs has no engine to choose
    if args.engine != "auto":
        options["engine"] = args.engine
    for name in dict.fromkeys(named["verify"] + named["compatible"] + named["consistent"]):
        c = _contract(name, contracts)
        if name in named["verify"]:
            out.append(("verify", name,
                        lambda c=c: checks.verify(c, args.backend, core=args.core, **options)))
        if name in named["compatible"]:
            out.append(("compatible", name,
                        lambda c=c: checks.is_compatible(c, args.backend, core=args.core,
                                                         **options)))
        if name in named["consistent"]:
            out.append(("consistent", name,
                        lambda c=c: checks.is_consistent(c, args.backend, core=args.core,
                                                         **options)))
    timed = _continuous(args) if getattr(args, "lipschitz", None) else None
    for refined, abstract in args.refines or []:
        if timed:         # in continuous time: what R shows and S knows made stricter
            for name, (_, refused) in ((refined, timed[0]), (abstract, timed[1])):
                for part in name.split("+"):
                    if part in refused:
                        raise ValueError(f"{part} cannot be read in continuous time: {refused[part]}")
            r, a = _contract(refined, timed[0][0]), _contract(abstract, timed[1][0])
            label = f"{refined} <= {abstract} (continuous time)"
        else:
            r, a = _contract(refined, contracts), _contract(abstract, contracts)
            label = f"{refined} <= {abstract}"
        if timed:
            from .sampled import not_shown
            out.append(("refines", label, lambda r=r, a=a: not_shown(checks.refines(r, a, args.backend,
                                                                                **options))))
            continue
        out.append(("refines", label,
                    lambda r=r, a=a: checks.refines(r, a, args.backend, **options)))
    for path, name in args.implementation or []:
        c = _contract(name, contracts)
        m = _model(path, c)
        out.append(("implementation", f"{m.name} |= {name}",
                    lambda m=m, c=c: checks.is_implementation(m, c, args.backend, **options)))
    for path, name in args.environment or []:
        c = _contract(name, contracts)
        m = _model(path, c)
        out.append(("environment", f"{m.name} |=E {name}",
                    lambda m=m, c=c: checks.is_environment(m, c, args.backend, **options)))
    for path, name in args.receptive or []:
        c = _contract(name, contracts)
        m = _model(path, c)
        out.append(("receptive", f"{m.name} for {name}",
                    lambda m=m, c=c: models.is_receptive(m, c, args.backend, **options)))
    for name in args.realizable or []:
        c = _contract(name, contracts)
        out.append(("realizable", name,
                    lambda c=c: gr1.is_realizable(c, core=args.core, **game)))
    for name in args.well_separated or []:
        c = _contract(name, contracts)
        out.append(("separated", name,
                    lambda c=c: gr1.is_well_separated(c, core=args.core, **game)))
    for name in args.vacuous or []:
        c = _contract(name, contracts)
        out.append(("vacuous", name,
                    lambda c=c: gr1.is_vacuous(c, core=args.core, **game)))
    for name in args.synthesize or []:
        c = _contract(name, contracts)
        out.append(("synthesize", name, lambda c=c: gr1.synthesize(c, **game)))
    return out


def _continuous(args) -> tuple:
    """The contracts of the file read at the samples for a refinement R <= S
    in continuous time (--period, --lipschitz): (for R, for S). R shows its
    assumptions and knows its guarantees, S the other way (chase_cps.sampled)."""
    from . import sampled
    if args.period is None:
        raise ValueError("--lipschitz needs --period: the time between two samples")
    if os.path.splitext(args.file)[1].lower() != ".ltl":
        raise ValueError("--lipschitz reads a file of the logics language (.ltl)")
    rates = {}
    for item in args.lipschitz:
        name, _, value = item.rpartition("=")
        try:
            rates[name or None] = float(value)
        except ValueError:
            raise ValueError(f"--lipschitz {item}: VARIABLE=RATE, or RATE for every variable") from None
    rates = rates[None] if list(rates) == [None] else {k: v for k, v in rates.items() if k}
    with open(args.file, encoding="utf-8") as f:
        text = sampled.in_steps(f.read(), args.period)
    out = []
    for a, g in (("show", "known"), ("known", "show")):
        changed, refused = sampled.spec(text, rates, args.period, a, g)
        with tempfile.TemporaryDirectory() as tmp:
            copy = os.path.join(tmp, os.path.basename(args.file))
            with open(copy, "w", encoding="utf-8") as f:
                f.write(changed)
            out.append((load_spec(copy, args.file), refused))
    return tuple(out)


def _parameters(given, option: str = "--parameter") -> dict:
    """{NAME: value} of the options NAME=VALUE (numbers as numbers)."""
    out = {}
    for g in given or ():
        name, eq, value = g.partition("=")
        if not eq or not name.strip():
            raise ValueError(f"{option} {g}: write NAME=VALUE")
        value = value.strip()
        out[name.strip()] = int(value) if re.fullmatch(r"-?\d+", value) else value
    return out


def _verilog(path: str) -> str:
    """The text of a Verilog file without its comments and its macros."""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = re.sub(r"//[^\n]*|/\*.*?\*/", "", f.read(), flags=re.S)
    return re.sub(r"^\s*`define(?:[^\n]*\\\n)*[^\n]*", "", text, flags=re.M)


def _modules(path: str) -> list[str]:
    """The names of the modules of a Verilog or SystemVerilog file."""
    return re.findall(r"^\s*module\s+(?:automatic\s+)?([A-Za-z_]\w*)", _verilog(path), re.M)


def _unset_parameters(path: str, top: str) -> list[str]:
    """The parameters of the module top written without a value
    (parameter N, or a macro such as `BSG_INV_PARAM(N))."""
    text = _verilog(path)
    m = re.search(r"\bmodule\s+(?:automatic\s+)?" + re.escape(top) + r"\s*#\s*\(", text)
    if not m:
        return []
    depth, i, items, start = 1, m.end(), [], m.end()
    while i < len(text) and depth:
        if text[i] in "([{":
            depth += 1
        elif text[i] in ")]}":
            depth -= 1
        if depth == 1 and text[i] == "," or depth == 0:
            items.append(text[start:i])
            start = i + 1
        i += 1
    names = [re.findall(r"[A-Za-z_]\w*", t) for t in items if "=" not in t]
    return [n[-1] for n in names if n and n[-1] not in ("parameter", "localparam")]


def _rtl(path: str, name: Optional[str] = None, parameters: Optional[dict] = None,
         defines: Optional[dict] = None):
    """The model of the RTL in path: its module, or the module called name
    (path:top names it), read with Yosys, with the values of ``parameters``
    and the macros ``defines``."""
    if ":" in os.path.basename(path):
        path, name = path.rsplit(":", 1)
    modules = _modules(path)
    if not modules:
        raise ValueError(f"{os.path.basename(path)} has no module (a file of macros or "
                         "declarations is read by the files that `include it)")
    top = name if name in modules else modules[0] if len(modules) == 1 else None
    if top is None:
        raise ValueError(f"{os.path.basename(path)} has the modules {', '.join(modules)}: "
                         "name one as FILE:MODULE")
    unset = [p for p in _unset_parameters(path, top) if p not in (parameters or {})]
    if unset:
        raise ValueError(f"{top} has parameters without a value ({', '.join(unset)}): give "
                         f"each a value, with --parameter {unset[0]}=VALUE, or a line "
                         f"// view: --parameter {unset[0]}=VALUE at the top of the file")
    from .rtl import RTLError
    files, near = [path], None
    while True:
        try:
            return models.Model.from_rtl(files, top, parameters=parameters, defines=defines)
        except RTLError as e:   # a module of another file: the file next to it that has it
            m = re.search(r"Module `\\?(\w+)' referenced", str(e))
            if near is None:
                d = os.path.dirname(os.path.abspath(path))
                near = {mod: os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith((".v", ".sv"))
                        for mod in _modules(os.path.join(d, f))}
            if not m or m.group(1) not in near or near[m.group(1)] in files:
                raise
            files.append(near[m.group(1)])


def _c_function(path: str):
    """FILE.c:FUNCTION, a function of a C file (checked with ESBMC or CBMC)."""
    from .cprograms import CFunction
    file, _, name = path.rpartition(":")
    if not file.endswith(".c") or not name:
        raise ValueError(f"{path}: a C function is FILE.c:FUNCTION")
    if not os.path.exists(file):
        raise ValueError(f"no file {file}")
    from . import cspec
    if cspec.has_clauses(file):       # checked without its clauses
        return cspec.function(file, name)
    return CFunction(file, name)


def _model(path: str, contract):
    """The model in an SMV file, in a JSON file (a state machine, or a
    controller of slugs synthesized from the contract), in Verilog or
    SystemVerilog (.v, .sv: the module of the contract's name, or the only
    one, or FILE:MODULE), read with Yosys, or a C function (FILE.c:FUNCTION)."""
    base = path.rsplit(":", 1)[0] if path.rsplit(":", 1)[0].endswith((".v", ".sv", ".c")) \
        else path
    if base.endswith(".c"):
        return _c_function(path)
    if base.endswith((".v", ".sv")):
        if not os.path.exists(base):
            raise ValueError(f"no file {base}")
        return _rtl(path, getattr(contract, "name", None))
    if not os.path.exists(path):
        raise ValueError(f"no file {path}")
    if path.endswith(".json"):
        with open(path) as f:
            data = json.load(f)
        if "nodes" in data:
            return models.Model.from_controller(data, contract,
                                                name=os.path.splitext(os.path.basename(path))[0])
        return models.Model.from_dict(data)
    from . import smvspec
    if smvspec.has_specs(path):       # checked without its specifications
        return smvspec.model(path)
    return models.Model.from_smv(path)


def _passed(kind: str, result) -> bool:
    return result.status == {"refines": VALID, "implementation": VALID, "environment": VALID, "realizable": REALIZABLE,
                             "synthesize": REALIZABLE, "separated": "separated",
                             "receptive": "receptive", "vacuous": "not_vacuous"}.get(kind, SAT)


def _indent(text) -> str:
    return textwrap.indent(textwrap.dedent(str(text)).strip("\n"), "    ")


def _report(kind: str, label: str, result) -> None:
    seconds = (result.assumptions.seconds + result.guarantees.seconds
               if kind == "refines" else result.seconds)
    extra = f"  ({result.failed} fail)" if kind == "refines" and result.failed else ""
    print(f"{kind:11} {label:40} {result.status:12} {seconds:7.2f} s{extra}")
    if kind == "refines":
        part = result.assumptions if result.failed == "assumptions" else result.guarantees
        if result.failed and part.trace is not None:
            print(f"  counterexample ({result.failed}):")
            print(_indent(part.trace))
        for p in (result.assumptions, result.guarantees):
            if p.reason:
                print(f"  {p.reason}")
    elif kind == "vacuous":
        for v in result.vacuous:
            print(f"  {v.output}: a winning strategy "
                  + ("never sets it" if v.mode == "never" else "stops setting it"))
            if v.core is not None and v.core.status == "found":
                for t in v.core.core:
                    print(f"    assumption {ltl.to_str(t)}")
        if result.reason:
            print(f"  {result.reason}")
    elif kind == "receptive" and result.status == "not_receptive":
        print(f"  refuses the input {result.details.get('input')} after the state "
              f"{result.details.get('state')}")
    elif kind == "verify":
        if result.status != SAT and result.feasible is not None:
            for part, r in (("compatible", result.compatible), ("consistent", result.consistent)):
                print(f"  {part:10} {r.status}")
            if result.feasible.core is not None:
                _report_core(result.feasible.core, guarantees_only=False)
        for r in (result.feasible, result.compatible, result.consistent):
            if r is not None and r.reason:
                print(f"  {r.reason}")
                break
    else:
        if result.status == "invalid" and result.trace is not None:
            print("  counterexample:")
            print(_indent(result.trace))
        if result.controller is not None:
            nodes = result.controller.get("nodes", {}) if isinstance(result.controller, dict) else {}
            what = ("strategy forcing the environment to violate its assumptions"
                    if kind == "separated" else "controller")
            print(f"  {what}: {len(nodes)} states (use --json to print it)")
        if result.status == "unrealizable" and result.counter_strategy:
            print("  counter-strategy of the environment:")
            print(_indent(result.counter_strategy))
        if result.core is not None:
            # the unrealizable core keeps every assumption: show its guarantees
            _report_core(result.core, guarantees_only=kind == "realizable")
        if result.reason:
            print(f"  {result.reason}")


def _report_core(core, guarantees_only: bool) -> None:
    if core.status != "found":
        print(f"  core: {core.status}  {core.reason}".rstrip())
        return
    c = core.core
    print(f"  core ({core.checks} checks):")
    parts = [("assumption", c.assumptions)] if not guarantees_only else []
    for part, terms in parts + [("guarantee", c.guarantees)]:
        for t in terms:
            print(f"    {part:10} {ltl.to_str(t)}")


def check(args) -> int:
    try:
        contracts = _read(args.file, args.period)
        todo = _checks(args, contracts)
    except (ValueError, RuntimeError) as e:
        print(f"chase-cps check: {e}", file=sys.stderr)
        return 2
    results, passed = [], True
    for kind, label, run in todo:
        result = run()
        passed = passed and _passed(kind, result)
        if args.json:
            results.append({"check": kind, "contracts": label, **result.to_dict()})
        else:
            _report(kind, label, result)
    if args.json:
        print(json.dumps({"passed": passed, "checks": results}, indent=2))
    return 0 if passed else 1


EXPORTS = ("smv", "smt", "gr1", "sva", "c", "spec", "json")


def export(args) -> int:
    """Write a check of a contract, or the contracts, in the language of a
    tool."""
    try:
        text = _quiet(lambda: _export(args))
    except (ValueError, RuntimeError) as e:
        print(f"chase-cps export: {e}", file=sys.stderr)
        return 2
    if args.output:
        with open(args.output, "w") as f:
            f.write(text)
    else:
        sys.stdout.write(text)
    return 0


def _export(args) -> str:
    from . import export as ex
    from .contract import to_spec
    from .cprograms import to_c
    from .gr1spec import to_gr1
    from .sva import to_sva
    contracts = _read(args.file)
    asked = [(k, getattr(args, k)) for k in ("verify", "compatible", "consistent", "refines",
                                              "implementation", "environment", "realizable")
             if getattr(args, k) is not None]
    if args.tool and args.to not in ("smv", "gr1"):
        raise ValueError(f"--to {args.to} takes no --tool")
    if args.to in ("sva", "spec", "json"):
        if asked:
            raise ValueError(f"--to {args.to} writes contracts: --contract, not a check")
        chosen = [_contract(n, contracts) for n in args.contract] if args.contract \
            else list(contracts.values())
        if args.to == "spec":
            return to_spec(chosen)
        if args.to == "json":
            return json.dumps({"contracts": [c.to_dict() for c in chosen]}, indent=2) + "\n"
        if len(chosen) != 1:
            raise ValueError(f"--to sva writes one contract: --contract, one of "
                             f"{', '.join(contracts)}")
        return to_sva(chosen[0])
    if len(asked) != 1 or args.contract:
        raise ValueError(f"--to {args.to} writes one check: --verify, --compat, --consist, "
                         "--refines, --impl, --env, or --realizable")
    kind, value = asked[0]
    check = {"compatible": "compat", "consistent": "consist", "implementation": "impl",
             "environment": "env"}.get(kind, kind)
    if args.to == "gr1":
        if check != "realizable":
            raise ValueError("--to gr1 writes --realizable")
        return to_gr1(_contract(value, contracts), tool=args.tool or "slugs")
    if check == "realizable":
        raise ValueError("--realizable: --to gr1")
    if args.to == "c":
        if check != "impl":
            raise ValueError("--to c writes --impl FILE.c:FUNCTION CONTRACT")
        return to_c("impl", _c_function(value[0]), _contract(value[1], contracts))
    if check in ("impl", "env"):
        c = _contract(value[1], contracts)
        if value[0].rpartition(":")[0].endswith(".c") or value[0].endswith(".c"):
            raise ValueError("a C function is written with --to c")
        arguments = (_model(value[0], c), c)
    elif check == "refines":
        arguments = tuple(_contract(n, contracts) for n in value)
    else:
        arguments = (_contract(value, contracts),)
    if args.to == "smv":
        return ex.to_smv(check, *arguments, tool=args.tool or "nuxmv")
    return ex.to_smt(check, *arguments)


def repair_command(args) -> int:
    """Repair the constants of the contracts so that a check passes."""
    try:
        r = _quiet(lambda: _repair(args))
    except (ValueError, RuntimeError) as e:
        print(f"chase-cps repair: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(r.to_dict(), indent=2))
    else:
        rounds = f"{r.rounds} round{'' if r.rounds == 1 else 's'}"
        print(f"repair      {r.status}  ({r.method}, {rounds}, {r.seconds:.2f} s)")
        for k, v in r.values.items():
            print(f"  {k} = {ltl.to_str(ltl.Num(v))}")
        if r.values:                    # the change, or the value of the term optimized
            what = (f"{args.maximize}, the most:" if getattr(args, "maximize", None)
                    else f"{args.minimize}, the least:" if getattr(args, "minimize", None) else "change")
            print(f"  {what} {ltl.to_str(ltl.Num(r.cost))}{' (optimal)' if r.optimal else ''}")
        if r.reason:
            print(f"  {r.reason}")
    return 0 if r.status in ("holds", "repaired") else 1


def _parameter(text: str):
    """NAME=LOW..HIGH, or NAME=LOW..HIGH:int."""
    m = re.fullmatch(r"\s*([A-Za-z_]\w*)\s*=\s*(-?[\d.]+)\s*\.\.\s*(-?[\d.]+)\s*(:int)?\s*", text)
    if not m:
        raise ValueError(f"--param {text}: NAME=LOW..HIGH, or NAME=LOW..HIGH:int")
    low, high = ltl.number(m.group(2)), ltl.number(m.group(3))
    return m.group(1), (low, high, "int") if m.group(4) else (low, high)


def _repair(args):
    from .repair import repair
    contracts = _read(args.file, args.period)
    asked = [(k, getattr(args, k)) for k in ("verify", "compatible", "consistent", "refines",
                                              "implementation", "environment")
             if getattr(args, k) is not None]
    if len(asked) != 1:
        raise ValueError("one check: --verify, --compat, --consist, --refines, --impl, or --env")
    kind, value = asked[0]
    check = {"compatible": "compat", "consistent": "consist", "implementation": "impl",
             "environment": "env"}.get(kind, kind)
    if check in ("impl", "env"):
        c = _contract(value[1], contracts)
        arguments = (_model(value[0], c), c)
    elif check == "refines":
        arguments = tuple(_contract(n, contracts) for n in value)
    else:
        arguments = (_contract(value, contracts),)
    parameters = dict(_parameter(p) for p in args.param)
    return repair(check, *arguments, parameters=parameters, minimize=args.minimize,
                  maximize=args.maximize, method=args.method, rounds=args.rounds,
                  timeout=args.timeout, time_limit=args.time_limit)


def _quiet(run):
    """run(), with what the CHASE libraries print on the standard output sent
    to the standard error."""
    sys.stdout.flush()
    saved = os.dup(1)
    os.dup2(2, 1)
    try:
        return run()
    finally:
        sys.stdout.flush()
        os.dup2(saved, 1)
        os.close(saved)


_VIEW_LINE = re.compile(r"^\s*(?:#|//)\s*view:(.*)$")
_PATH_OPTIONS = {"--environment", "--implementation", "--elk"}


def _file_options(path: str) -> list[str]:
    """The options of chase-cps view written in the file, in comments at its
    top ("# view: ..." in the logics language, "// view: ..." in Verilog),
    with their files taken from the folder of the file when they are there
    (an editor draws its text from a copy elsewhere, in the folder of the
    file: the names then stay as they are)."""
    import shlex
    found = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = _VIEW_LINE.match(line)
                if m:
                    found += shlex.split(m.group(1))
                elif line.strip() and not line.lstrip().startswith(("#", "//")):
                    break                       # the options are at the top
    except OSError:
        return []
    out, after = [], None
    for t in found:
        if after in _PATH_OPTIONS and not t.startswith("-") and not os.path.isabs(t):
            near = os.path.join(os.path.dirname(os.path.abspath(path)), t)
            if os.path.exists(re.sub(r"(\.s?v|\.c):\w+$", r"\1", near)):
                t = near
        out.append(t)
        after = t if t.startswith("-") else None
    return out


def _with_file_options(argv: list[str]) -> list[str]:
    """argv of chase-cps view, with the options written in the file first
    (those given on the command line come after, and add to them)."""
    if not argv or argv[0] != "view":
        return argv
    for i, a in enumerate(argv[1:], 1):
        if not a.startswith("-") and os.path.isfile(a):
            return argv[:i + 1] + _file_options(a) + argv[i + 1:]
    return argv


def view(args) -> int:
    """Draws the contracts of a specification; with --serve, in a page that
    is drawn again whenever the file changes."""
    from . import viz
    from .record import results_path
    checks = not args.no_checks
    results = None if args.no_results else (args.results or results_path(args.file))

    def progress(event):              # each result as soon as it is known, for an editor
        print("progress: " + json.dumps(event), file=sys.stderr, flush=True)
    shown = progress if args.progress else None

    first = args

    def make() -> dict:
        args = first
        if first.serve and hasattr(first, "reparse"):   # the options of the file, as it is now
            try:
                args = first.reparse()
            except SystemExit:
                raise ValueError("the options of the file (# view: ...) cannot be read") from None
        if args.format == "json" and args.output in (None, "-"):    # the JSON alone on the standard output
            return _quiet(lambda: viz.from_spec(args.file, args.contracts or (), args.refines or (),
                                                args.environment or (), check=args.check and checks,
                                                verify=args.verify and checks,
                                                realizable=args.realizable and checks,
                                                timeout=args.timeout, open=args.open or (),
                                                implementations=args.implementation or (),
                                                results=results, budget=args.budget,
                                                progress=shown, period=args.period,
                                                parameters=_parameters(args.parameter),
                                                defines=_parameters(args.define, "--define")))
        return viz.from_spec(args.file, args.contracts or (), args.refines or (),
                             args.environment or (), check=args.check and checks,
                             verify=args.verify and checks, realizable=args.realizable and checks,
                             timeout=args.timeout, open=args.open or (),
                             implementations=args.implementation or (), results=results,
                             budget=args.budget, progress=shown, period=args.period,
                             parameters=_parameters(args.parameter),
                             defines=_parameters(args.define, "--define"))

    if args.serve:
        try:
            return viz.serve(make, args.file, args.port, args.host, elk=args.elk)
        except ValueError as e:
            print(f"chase-cps view: {e}", file=sys.stderr)
            return 2
    try:
        d = make()
    except (ValueError, RuntimeError) as e:
        print(f"chase-cps view: {e}", file=sys.stderr)
        return 2
    if args.format == "json":
        text = json.dumps(d)
        if args.output in (None, "-"):
            print(text)
            return 0
    else:
        text = viz.html(d, elk=args.elk)
    out = args.output or os.path.splitext(args.file)[0] + ".html"
    with open(out, "w", encoding="utf-8") as f:
        f.write(text)
    print(out)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="chase-cps", description="CHASE command line")
    parser.add_argument("--version", action="version", version=f"chase-cps {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="show the CHASE library and the back ends found")
    p.set_defaults(run=doctor)

    p = sub.add_parser("install", help="install a back end in ~/.chase (or $CHASE_HOME)")
    p.add_argument("tool", choices=tools.TOOLS)
    p.add_argument("--accept-license", action="store_true",
                   help="accept the license of nuXmv (academic and non-commercial use only)")
    p.set_defaults(run=install)

    p = sub.add_parser(
        "check", help="check the contracts of a specification",
        description="Check the contracts of a specification in the logics language of "
        "CHASE, or of a JSON file, as the commands verify, refines, and synthesize of "
        "logics_tool. Without options, verifies every contract: its assumptions and "
        "guarantees can hold together (A & G satisfiable). A contract argument can be NAME or NAME+NAME+... "
        "for the composition of the contracts. The exit status is 0 when every check "
        "passes, 1 when a check fails or does not finish, and 2 on an error in the input.")
    p.add_argument("file")
    p.add_argument("--contracts", nargs="+", metavar="CONTRACT",
                   help="the contracts for --verify, --compat, and --consist without "
                        "contracts (default: all)")
    g = p.add_argument_group("checks on contracts (nuXmv)")
    g.add_argument("--verify", nargs="*", metavar="CONTRACT",
                   help="the assumptions and the guarantees can hold together, A & G "
                        "satisfiable (the default)")
    g.add_argument("--compat", "--compatible", nargs="*", dest="compatible", metavar="CONTRACT",
                   help="some environment satisfies A")
    g.add_argument("--consist", "--consistent", nargs="*", dest="consistent", metavar="CONTRACT",
                   help="some behavior satisfies A -> G")
    g.add_argument("--refines", nargs=2, action="append", metavar=("C1", "C2"),
                   help="C1 refines C2 (may be repeated)")
    g = p.add_argument_group("continuous time (a step is a sample)")
    g.add_argument("--period", metavar="SECONDS", type=float,
                   help="the time between two steps; the intervals may then be written with "
                        "times, G[0s,2s], F[0ms,500ms]")
    g.add_argument("--lipschitz", nargs="+", metavar="VAR=RATE",
                   help="how fast each variable changes, per second (or one RATE for all): "
                        "--refines then holds in continuous time, between the samples too")
    g.add_argument("--impl", "--implementation", nargs=2, action="append", dest="implementation",
                   metavar=("MODEL", "CONTRACT"),
                   help="the state machine in MODEL (an SMV file, or a JSON file: a state "
                        "machine or a controller of slugs), or the C function in "
                        "FILE.c:FUNCTION (ESBMC, CBMC), is an implementation of CONTRACT")
    g.add_argument("--implements", nargs=2, action="append", dest="implementation",
                   metavar=("MODEL", "CONTRACT"), help=argparse.SUPPRESS)
    g.add_argument("--env", "--environment", nargs=2, action="append", dest="environment",
                   metavar=("MODEL", "CONTRACT"),
                   help="the state machine in MODEL is an environment of CONTRACT: its "
                        "behaviors satisfy the assumptions")
    g.add_argument("--recep", "--receptive", nargs=2, action="append", dest="receptive",
                   metavar=("MODEL", "CONTRACT"),
                   help="the state machine in MODEL accepts every input that the "
                        "assumptions of CONTRACT allow")
    g = p.add_argument_group("GR(1) synthesis (slugs)")
    g.add_argument("--realizable", action="append", metavar="CONTRACT",
                   help="GR(1) realizability (may be repeated)")
    g.add_argument("--synthesize", action="append", metavar="CONTRACT",
                   help="GR(1) synthesis of a controller (may be repeated)")
    g.add_argument("--well-separated", action="append", metavar="CONTRACT",
                   help="the component cannot win by forcing the environment to violate "
                        "its assumptions")
    g.add_argument("--vacuous", action="append", metavar="CONTRACT",
                   help="the component can win without an output that a liveness guarantee "
                        "asks for (vacuity in synthesis)")
    p.add_argument("--core", action="store_true",
                   help="when a check fails, give a minimal set of terms that explains it")
    p.add_argument("--backend", default="auto", choices=["auto", "nuxmv", "nusmv", "esbmc", "cbmc"])
    p.add_argument("--engine", default="auto",
                   choices=["auto", "ic3", "bdd", "bmc", "portfolio"],
                   help="engine of nuXmv or NuSMV: auto runs IC3 and BDDs at the same time "
                        "with nuXmv (portfolio); bdd is fast when a counterexample needs a "
                        "long loop")
    p.add_argument("--timeout", type=float, default=300, help="seconds per check")
    p.add_argument("--json", action="store_true", help="print the results as JSON")
    p.set_defaults(run=check)

    p = sub.add_parser(
        "export", help="write a check as the input of a tool",
        description="Write a check in the language of a tool, for the tools one runs "
        "oneself. The checks are named as in chase-cps check: --verify, --compat, "
        "--consist, --refines, --impl, --env (smv: nuXmv, NuSMV; smt: z3, cvc5; c: "
        "--impl of a C function, ESBMC, CBMC), and --realizable (gr1: slugs, gr1c); each "
        "question of the check has its name and how to read the answer. sva writes a "
        "contract as a SystemVerilog checker; spec and json write contracts (all of them "
        "without --contract).")
    p.add_argument("file")
    p.add_argument("--to", required=True, choices=EXPORTS, help="the language")
    p.add_argument("--tool", help="the tool, where the files of two tools differ: smv "
                   "(nuxmv, nusmv) and gr1 (slugs, gr1c)")
    g = p.add_argument_group("the check (one)")
    g.add_argument("--verify", metavar="CONTRACT")
    g.add_argument("--compat", "--compatible", dest="compatible", metavar="CONTRACT")
    g.add_argument("--consist", "--consistent", dest="consistent", metavar="CONTRACT")
    g.add_argument("--refines", nargs=2, metavar=("C1", "C2"))
    g.add_argument("--impl", "--implementation", nargs=2, dest="implementation",
                   metavar=("MODEL", "CONTRACT"),
                   help="MODEL: SMV, JSON, or FILE.c:FUNCTION for --to c")
    g.add_argument("--env", "--environment", nargs=2, dest="environment",
                   metavar=("MODEL", "CONTRACT"))
    g.add_argument("--realizable", metavar="CONTRACT")
    p.add_argument("--contract", nargs="+", metavar="CONTRACT",
                   help="for sva, spec, json: the contracts (NAME, or NAME+NAME+... for the "
                        "composition)")
    p.add_argument("-o", "--output", help="the file to write (default: the standard output)")
    p.set_defaults(run=export)

    p = sub.add_parser(
        "repair", help="find the values of constants that make a check pass",
        description="Find the values of constants of the contracts (constant in a "
        "specification file, constants in JSON) that make a check pass, at the least "
        "cost: by default the least change, the sum of |p - p0|. The checks are named as "
        "in chase-cps check. The values are checked by the check itself; when the check "
        "passes with the present values, the result is holds. The exit status is 0 when the "
        "check holds or is repaired, 1 when no values in the ranges pass or the repair does "
        "not finish, and 2 on an error in the input.")
    p.add_argument("file")
    p.add_argument("--period", metavar="SECONDS", type=float,
                   help="the time between two steps: the intervals may be written with times, "
                        "G[0s,2s]")
    g = p.add_argument_group("the check (one)")
    g.add_argument("--verify", metavar="CONTRACT")
    g.add_argument("--compat", "--compatible", dest="compatible", metavar="CONTRACT")
    g.add_argument("--consist", "--consistent", dest="consistent", metavar="CONTRACT")
    g.add_argument("--refines", nargs=2, metavar=("C1", "C2"))
    g.add_argument("--impl", "--implementation", nargs=2, dest="implementation",
                   metavar=("MODEL", "CONTRACT"), help="MODEL: SMV, JSON, or FILE.c:FUNCTION")
    g.add_argument("--env", "--environment", nargs=2, dest="environment",
                   metavar=("MODEL", "CONTRACT"))
    p.add_argument("--param", action="append", required=True, metavar="NAME=LOW..HIGH[:int]",
                   help="a constant to repair and its range (may be repeated)")
    p.add_argument("--minimize", metavar="TERM", help="the cost: a term over the parameters")
    p.add_argument("--maximize", metavar="TERM")
    p.add_argument("--method", default="auto",
                   choices=["auto", "projection", "counterexamples", "enumeration"])
    p.add_argument("--rounds", type=int, help="rounds of counterexamples at most (default 50, or "
                                                    "none with --time-limit)")
    p.add_argument("--time-limit", type=float, metavar="SECONDS",
                   help="stop the repair after SECONDS: unknown, with the least cost proved so "
                        "far when there is one")
    p.add_argument("--timeout", type=float, default=300, help="seconds per check")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p.set_defaults(run=repair_command)

    p = sub.add_parser(
        "view", help="draw the contracts of a specification",
        description="Draw the contracts of a specification in the logics language of CHASE, "
        "of a JSON file, or of SystemVerilog Assertions (.sv), or a Verilog module (.v), as a web "
        "page. Options can be written at the top of the file (# view: ...). A contract argument can be NAME+NAME+... for the "
        "composition of the contracts, drawn as a box with the contracts inside. With "
        "--serve, the page is served on this computer and drawn again whenever the file "
        "changes.")
    p.add_argument("file")
    p.add_argument("--contracts", nargs="+", metavar="CONTRACT",
                   help="the contracts to draw (default: all)")
    p.add_argument("--refines", nargs=2, action="append", metavar=("REFINED", "ABSTRACT"),
                   help="draw REFINED inside ABSTRACT (may be repeated)")
    p.add_argument("--environment", nargs=2, action="append", metavar=("MODEL", "CONTRACT"),
                   help="draw the state machine in MODEL as an environment of CONTRACT, on "
                        "its left (may be repeated)")
    p.add_argument("--implementation", nargs=2, action="append", metavar=("MODEL", "CONTRACT"),
                   help="draw CONTRACT as a component with its model: SMV, JSON, or RTL (.v, "
                        ".sv, FILE:MODULE), read with Yosys (may be repeated)")
    p.add_argument("--check", action="store_true",
                   help="check that the assumptions and the guarantees of each contract can "
                        "hold together (A∧G, with the core when they cannot), and the "
                        "refinements, implementations, and environments drawn (nuXmv or NuSMV)")
    p.add_argument("--verify", action="store_true",
                   help="check that each contract drawn is compatible and consistent; when "
                        "its terms cannot hold together, mark them")
    p.add_argument("--realizable", action="store_true",
                   help="check that each contract drawn is realizable (GR(1), slugs); when "
                        "it is not, mark the guarantees of the core")
    p.add_argument("-o", "--output", help="the page to write (default: FILE with .html)")
    p.add_argument("--open", nargs="+", metavar="CONTRACT",
                   help="draw these contracts open: their terms, and the core of a check "
                        "that fails")
    p.add_argument("--format", choices=("html", "json"), default="html",
                   help="the page (html), or the data of the diagram (json; on the standard "
                        "output without -o), for a page that draws it again in place")
    p.add_argument("--no-checks", action="store_true",
                   help="draw the structure only: leave out --check, --verify, and --realizable "
                        "(an editor draws as one types, and checks on save)")
    p.add_argument("--elk", metavar="PATH",
                   help="put elk.bundled.js (elkjs 0.9) from PATH in the page, for a page that "
                        "works offline (default: load it from a CDN)")
    p.add_argument("--serve", action="store_true",
                   help="serve the page, and draw it again when the file changes")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--host", default="127.0.0.1",
                   help="the address to serve on (0.0.0.0 in a Docker container)")
    p.add_argument("--timeout", type=float, default=60, help="seconds per check")
    p.add_argument("--budget", type=float, metavar="SECONDS",
                   help="start no check after SECONDS; the checks left are not marked")
    p.add_argument("--results", metavar="FILE",
                   help="where the results of --check are kept (default: FILE.results.json next "
                        "to the file); a check of contracts that have not changed is not run again")
    p.add_argument("--no-results", action="store_true", help="keep no results")
    p.add_argument("--period", metavar="SECONDS",
                   help="the time between two steps (the sampling period): the steps of a "
                        "counterexample are drawn as times, t = step x SECONDS")
    p.add_argument("--progress", action="store_true",
                   help="write each result of --check on the standard error as soon as it is "
                        "known (lines 'progress: {json}'), for an editor")
    p.add_argument("--parameter", action="append", metavar="NAME=VALUE",
                   help="the value of a parameter of the module of a Verilog file drawn alone "
                        "(may be repeated)")
    p.add_argument("--define", action="append", metavar="NAME=VALUE",
                   help="a macro for the Verilog file drawn alone, as `define (may be repeated)")
    p.set_defaults(run=view)

    given = sys.argv[1:] if argv is None else list(argv)
    args = parser.parse_args(_with_file_options(given))
    # chase-cps view --serve reads the options of the file again when it changes
    args.reparse = lambda: parser.parse_args(_with_file_options(given))
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
