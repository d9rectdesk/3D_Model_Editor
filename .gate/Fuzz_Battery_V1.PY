# Fuzz_Battery_V1.PY - the estate battery-and-fuzz analysis tool.
# What it does: before any input case runs, a code-checking stage reads
# the target itself - a SYNTAX leg (the target compiles) and a STRUCTURE
# leg (every called name resolves, and a staged program's step chain is
# whole: steps exist, are reachable in order, hand their data over with
# matching calls, and none stands dead) - then a DEPENDENCY leg (every
# import and named resource resolves), and - where the spec declares
# the format - a FORMAT leg (code and detail lines alternating through
# the file, every detail line carrying its code's source). Then it runs
# the target's battery
# (known-good inputs judged against their expected output shapes) and a
# targeted fuzz set generated from the target's own interface (empty,
# whitespace, over-long, malformed, duplicate, boundary, encoding,
# missing-file), and the behavioral legs over those runs: REPEAT (a
# second identical run changes nothing), STATE-SAFETY (a failing case
# leaves state byte-identical), RECOVERY (after a crash the next valid
# case still passes), HONEST-FAILURE (an error case never exits 0 in
# silence), CONCURRENCY (simultaneous runs hold their verdicts and
# their state), PERFORMANCE (no valid case is slow against the target's
# own median), and CONFIG (missing or malformed configuration draws a
# named refusal). Three more legs came from the GitHub Actions and
# Playwright census (2026-12-11): GOLDEN (a valid case's full output
# stands byte-identical to its committed baseline - the value-snapshot
# check, with --update-baselines as the baseline-refresh mode), FLAKY
# (every case re-run on a fresh area; a verdict that changes between
# passes is a finding, never a quiet pass), and MATRIX (the valid
# cases run under every Python interpreter standing on this machine,
# and the seed case under shifted timezones - the local form of the
# project/version matrix). On any finding the record preserves an
# evidence bundle - the failing input, the captured output and error
# streams, and the exact command - the trace, retained on failure
# only. One analysis record per run; every finding carries
# its exact file and line, or BEHAVIOR-ONLY where no single line
# carries it, and its minimal reproduction.
# Source: Duke, original work (Solomon's order, 2026-12-11).

import ast
import builtins
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tokenize

# Verdict words. A battery case passes only as PASS. A fuzz case is a
# finding only as CRASH or HUNG; REFUSED_CLEAN is a pass shape for fuzz.
PASS = "PASS"
WRONG = "WRONG_ANSWER"
CRASH = "CRASH"
HUNG = "HUNG"
REFUSED = "REFUSED_CLEAN"
SKIPPED = "SKIPPED"

# Leg verdict words. A leg reads PASS, FAIL, or NOT_APPLICABLE with the
# reason named in the record - never a silent skip. The syntax leg
# alone reads NOT_AVAILABLE when no checker for the target's language
# stands on this machine.
FAIL = "FAIL"
NOT_APPLICABLE = "NOT_APPLICABLE"
NOT_AVAILABLE = "NOT_AVAILABLE"


def Run_Once(Road, Program, Text, Timeout, Err_Path, Cwd=None,
             Interp=None, Env=None):
    # Runs the target once with Text delivered by the named road.
    # Returns (exit code or None, stdout text, hung flag).
    # The child's error stream is written to Err_Path, never discarded.
    # Interp names the interpreter (the MATRIX leg's axis); Env, when
    # given, replaces the child's environment whole.
    Data = Text.encode("utf-8")
    Args = [Interp or sys.executable, Program]
    Tmp_Path = None
    if Road == "argv":
        Args.append(Text)
    elif Road == "files":
        Fd, Tmp_Path = tempfile.mkstemp(prefix="fuzzbattery_")
        with os.fdopen(Fd, "wb") as Handle:
            Handle.write(Data)
        Args.append(Tmp_Path)
    try:
        Done = subprocess.run(Args, input=Data if Road == "stdin" else None,
                              capture_output=True, timeout=Timeout, cwd=Cwd,
                              env=Env)
        Exit, Out, Err, Hung = Done.returncode, Done.stdout, Done.stderr, False
    except subprocess.TimeoutExpired as Exp:
        Exit, Out, Err, Hung = None, Exp.stdout or b"", Exp.stderr or b"", True
    except ValueError:
        # An argument carrying a null byte cannot be delivered by exec;
        # the road itself refuses it, which is a clean refusal.
        with open(Err_Path, "wb") as Handle:
            Handle.write(b"road cannot carry a null byte in an argument")
        return 0, "", False
    with open(Err_Path, "wb") as Handle:
        Handle.write(Err)
    if Tmp_Path and os.path.exists(Tmp_Path):
        os.remove(Tmp_Path)
    return Exit, Out.decode("utf-8", "replace"), Hung


def Err_Text(Err_Path):
    with open(Err_Path, "rb") as Handle:
        return Handle.read().decode("utf-8", "replace")


def Judge_Battery(Exit, Out, Err, Hung, Case):
    # A valid case: PASS only on the expected exit and every expected
    # output fragment present, with no unhandled traceback.
    if Hung:
        return HUNG
    if "Traceback" in Err:
        return CRASH
    if Exit != Case.get("expect_exit", 0):
        return WRONG
    for Fragment in Case.get("expect_contains", []):
        if Fragment not in Out:
            return WRONG
    return PASS


def Judge_Fuzz(Exit, Out, Err, Hung):
    # A fuzz case: handled means exit 0 (PASS) or a named refusal with no
    # traceback (REFUSED_CLEAN). A traceback, or a nonzero exit with no
    # error words at all, is a crash. A timeout is a hang.
    if Hung:
        return HUNG
    if "Traceback" in Err:
        return CRASH
    if Exit == 0:
        return PASS
    if Err.strip():
        return REFUSED
    return CRASH


def Snapshot_Dir(Root):
    # The byte shape of a scratch area: every file under Root, named by
    # its relative path and hashed by content. Two snapshots are equal
    # only when the areas stand byte-identical in names and contents.
    Snap = {}
    for Dir, _Sub, Files in os.walk(Root):
        for Name in Files:
            Path = os.path.join(Dir, Name)
            Rel = os.path.relpath(Path, Root)
            with open(Path, "rb") as Handle:
                Snap[Rel] = hashlib.md5(Handle.read()).hexdigest()
    return Snap


def Prep_Scratch(Spec, Mode="good"):
    # A fresh scratch area for one run or one session. When the spec
    # names a configuration file, Mode "good" seeds the spec's good
    # content, Mode "bad" seeds malformed content, and Mode "none"
    # seeds nothing - the CONFIG leg's three states.
    Root = tempfile.mkdtemp(prefix="fuzzbattery_scratch_")
    if Spec.get("config_file"):
        Target = os.path.join(Root, Spec["config_file"])
        if Mode == "good" and Spec.get("config_good") is not None:
            with open(Target, "w", encoding="utf-8") as Handle:
                Handle.write(Spec["config_good"])
        elif Mode == "bad":
            with open(Target, "w", encoding="utf-8") as Handle:
                Handle.write("{ this is not valid configuration ,,,\n")
    # The spec's seed files are the fixture road: any file the target
    # expects to find standing in its working area, written before
    # every run - the local form of Playwright's fixtures and of
    # network mocking (the dependency is supplied, never really hit).
    for Name, Content in (Spec.get("seed_files") or {}).items():
        Target = os.path.join(Root, Name)
        Parent = os.path.dirname(Target)
        if Parent:
            os.makedirs(Parent, exist_ok=True)
        with open(Target, "w", encoding="utf-8") as Handle:
            Handle.write(Content)
    return Root


def Run_Case(Spec, Kind, Name, Text, Err_Dir, Case=None, Scratch=None,
             Interp=None, Env=None):
    # Runs one case bounded by the spec timeout and returns its record.
    # The case runs inside a scratch area - a fresh one unless the
    # caller hands a session's area in - and the record carries the
    # output, the error text, and the scratch area's byte shape after
    # the run, for the legs that judge answers and state.
    Err_Path = os.path.join(Err_Dir, Kind + "_" + Name + ".err")
    Start = time.time()
    if Scratch is None:
        Scratch = Prep_Scratch(Spec)
    if Kind == "fuzz_duplicate":
        # The same input submitted twice; both runs must be handled.
        Verdicts = []
        Out = ""
        for _ in range(2):
            Exit, Out, Hung = Run_Once(Spec["road"], Spec["_program"], Text,
                                       Spec["_timeout"], Err_Path, Scratch,
                                       Interp, Env)
            Verdicts.append(Judge_Fuzz(Exit, Out, Err_Text(Err_Path), Hung))
        Verdict = CRASH if CRASH in Verdicts else (
            HUNG if HUNG in Verdicts else Verdicts[0])
        return {"kind": Kind, "name": Name, "input": Text,
                "verdict": Verdict, "exit": None,
                "seconds": round(time.time() - Start, 3),
                "_out": Out, "_err": Err_Text(Err_Path),
                "_state": Snapshot_Dir(Scratch)}
    Exit, Out, Hung = Run_Once(Spec["road"], Spec["_program"], Text,
                               Spec["_timeout"], Err_Path, Scratch,
                               Interp, Env)
    Err = Err_Text(Err_Path)
    if Kind == "battery":
        Verdict = Judge_Battery(Exit, Out, Err, Hung, Case)
    else:
        Verdict = Judge_Fuzz(Exit, Out, Err, Hung)
    return {"kind": Kind, "name": Name, "input": Text, "verdict": Verdict,
            "exit": Exit, "seconds": round(time.time() - Start, 3),
            "_out": Out, "_err": Err, "_state": Snapshot_Dir(Scratch)}


def Shrink(Spec, Record, Err_Dir):
    # Finds the smallest input that still produces the same verdict class,
    # by trying progressively smaller candidates while the failure holds.
    Best = Record["input"]
    if not Best:
        return Best
    Budget = [60]

    def Holds(Candidate):
        if Budget[0] <= 0 or Candidate == Best:
            return False
        Budget[0] -= 1
        Probe = Run_Case(Spec, Record["kind"], "shrink", Candidate, Err_Dir,
                         Record.get("_case"))
        return Probe["verdict"] == Record["verdict"]

    Changed = True
    while Changed and Budget[0] > 0:
        Changed = False
        for Cut in (len(Best) // 2, len(Best) // 4, 1):
            if Cut <= 0 or len(Best) <= 1:
                continue
            for Candidate in (Best[:len(Best) - Cut], Best[Cut:]):
                if len(Candidate) < len(Best) and Holds(Candidate):
                    Best = Candidate
                    Changed = True
                    break
            if Changed:
                break
    return Best


def Fuzz_Cases(Spec):
    # Generates the targeted fuzz set from the target's own valid cases.
    Valid = Spec["valid_cases"]
    Texts = [Case["input"] for Case in Valid]
    Base = max(Texts, key=len) if Texts else ""
    Cases = [("fuzz", "empty", "")]
    Cases.append(("fuzz", "whitespace_only", "   \t\n  "))
    for Factor in (10, 100):
        if Base:
            Reps = math.ceil((len(Base) * Factor) / len(Base))
            Cases.append(("fuzz", "over_long_x" + str(Factor), Base * Reps))
        else:
            Cases.append(("fuzz", "over_long_x" + str(Factor), "x" * Factor))
    Cases.append(("fuzz", "malformed_truncated", Base[:len(Base) // 2]))
    Broken = re.sub(r"[)\]}\"'`]", "", Base) + ' "([{'
    Cases.append(("fuzz", "malformed_broken_marks", Broken))
    Cases.append(("fuzz_duplicate", "duplicate_submission", Base))
    Numbers = []
    for Text in Texts:
        for Match in re.findall(r"-?\d+", Text):
            if int(Match) not in Numbers:
                Numbers.append(int(Match))
    for Number in Numbers[:3]:
        Host = next(T for T in Texts if str(Number) in T)
        for Label, Value in (("zero", 0), ("minus_one", -1),
                             ("off_by_one_low", Number - 1),
                             ("off_by_one_high", Number + 1),
                             ("maximum", 2147483647)):
            Cases.append(("fuzz", "boundary_" + Label + "_" + str(Number),
                          Host.replace(str(Number), str(Value), 1)))
    Cases.append(("fuzz", "encoding_non_ascii", Base + " unïcödé ☃"))
    Cases.append(("fuzz", "encoding_null_bytes", "a\x00b\x00c"))
    if Spec["road"] == "files":
        Cases.append(("fuzz_missing", "missing_file", ""))
    return Cases


def Run_Missing_File(Spec, Err_Dir):
    # The files road with a path that does not stand: the target must
    # refuse it clean or handle it, never crash or hang.
    Err_Path = os.path.join(Err_Dir, "fuzz_missing_missing_file.err")
    Missing = os.path.join(tempfile.gettempdir(), "fuzzbattery_no_such_file")
    if os.path.exists(Missing):
        os.remove(Missing)
    Start = time.time()
    try:
        Done = subprocess.run([sys.executable, Spec["_program"], Missing],
                              capture_output=True, timeout=Spec["_timeout"])
        Exit, Err, Hung = Done.returncode, Done.stderr, False
    except subprocess.TimeoutExpired as Exp:
        Exit, Err, Hung = None, Exp.stderr or b"", True
    with open(Err_Path, "wb") as Handle:
        Handle.write(Err)
    Verdict = Judge_Fuzz(Exit, "", Err.decode("utf-8", "replace"), Hung)
    return {"kind": "fuzz_missing", "name": "missing_file", "input": Missing,
            "verdict": Verdict, "exit": Exit,
            "seconds": round(time.time() - Start, 3)}


def Syntax_Leg(Program):
    # Compiles the target with the checker that stands for its
    # language: the interpreter's own compile for Python, node --check
    # or bash -n where those stand. A failure is SYNTAX_FAIL with the
    # file and line, and the target runs no further. Where no checker
    # stands, the leg reads NOT_AVAILABLE - never a silent pass.
    Ext = os.path.splitext(Program)[1].lower()
    if Ext == ".py":
        with open(Program, "r", encoding="utf-8") as Handle:
            Source = Handle.read()
        try:
            compile(Source, Program, "exec")
        except SyntaxError as Err:
            return FAIL, [{"kind": "syntax", "name": "syntax_error",
                           "verdict": "SYNTAX_FAIL",
                           "location": Program + ":" +
                           str(Err.lineno or 0), "repro": "",
                           "detail": "the target does not compile: " +
                           str(Err.msg)}]
        return PASS, []
    Checker = None
    if Ext == ".js" and shutil.which("node"):
        Checker = ["node", "--check", Program]
    elif Ext == ".sh" and shutil.which("bash"):
        Checker = ["bash", "-n", Program]
    if Checker is not None:
        Done = subprocess.run(Checker, capture_output=True, timeout=30)
        if Done.returncode == 0:
            return PASS, []
        Text = Done.stderr.decode("utf-8", "replace")
        Match = re.search(r":(\d+)\s", Text) or \
            re.search(r"line (\d+)", Text)
        Line = Match.group(1) if Match else "0"
        return FAIL, [{"kind": "syntax", "name": "syntax_error",
                       "verdict": "SYNTAX_FAIL",
                       "location": Program + ":" + Line, "repro": "",
                       "detail": "the target does not compile"}]
    return NOT_AVAILABLE, []


def Defined_Names(Tree):
    # Every name the program itself provides: its function and class
    # definitions, its imports, every assigned name, every parameter,
    # and the builtins.
    Names = set(dir(builtins))
    Funcs = {}
    for Node in ast.walk(Tree):
        if isinstance(Node, ast.Import):
            for Alias in Node.names:
                Names.add((Alias.asname or Alias.name).split(".")[0])
        elif isinstance(Node, ast.ImportFrom):
            for Alias in Node.names:
                Names.add(Alias.asname or Alias.name)
        elif isinstance(Node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            Funcs.setdefault(Node.name, Node)
            Names.add(Node.name)
        elif isinstance(Node, ast.ClassDef):
            Names.add(Node.name)
        elif isinstance(Node, ast.Name) and \
                isinstance(Node.ctx, ast.Store):
            Names.add(Node.id)
        elif isinstance(Node, ast.arg):
            Names.add(Node.arg)
        elif isinstance(Node, ast.ExceptHandler) and Node.name:
            Names.add(Node.name)
    return Names, Funcs


def Handoff_Issue(Call, FNode):
    # Checks one call against the receiving function's own signature:
    # the positional count and the keyword names, statically, as far
    # as the code allows. Returns the mismatch in words, or None when
    # the hand-off holds. A call through * or ** is left unjudged.
    Args = FNode.args
    Pos = [A.arg for A in Args.posonlyargs + Args.args]
    Kwonly = [A.arg for A in Args.kwonlyargs]
    if any(isinstance(A, ast.Starred) for A in Call.args):
        return None
    if any(K.arg is None for K in Call.keywords):
        return None
    Given = len(Call.args)
    if Args.vararg is None and Given > len(Pos):
        return "passes " + str(Given) + \
               " positional values to a step taking " + str(len(Pos))
    if Args.kwarg is None:
        for K in Call.keywords:
            if K.arg not in Pos and K.arg not in Kwonly:
                return "passes the name " + str(K.arg) + \
                       " which the receiving step does not take"
    Required = Pos[:len(Pos) - len(Args.defaults)] if Pos else []
    Supplied = {K.arg for K in Call.keywords}
    Missing = [P for I, P in enumerate(Required)
               if I >= Given and P not in Supplied]
    if Missing:
        return "never supplies the required " + ", ".join(Missing)
    return None


def Ordered_Calls(Node):
    # Bare-name calls inside one body, in source order, never
    # descending into a nested definition.
    Found = []

    def Visit(Inner):
        for Child in ast.iter_child_nodes(Inner):
            if isinstance(Child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.ClassDef)):
                continue
            if isinstance(Child, ast.Call) and \
                    isinstance(Child.func, ast.Name):
                Found.append(Child)
            Visit(Child)

    Visit(Node)
    return Found


def Entry_Calls(Tree):
    # Bare-name calls standing at module level, in order - the
    # program's entry sequence.
    Found = []

    def Visit(Inner):
        for Child in ast.iter_child_nodes(Inner):
            if isinstance(Child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.ClassDef)):
                continue
            if isinstance(Child, ast.Call) and \
                    isinstance(Child.func, ast.Name):
                Found.append(Child)
            Visit(Child)

    Visit(Tree)
    return Found


def Declared_Steps(Tree):
    # A module-level list whose name speaks of steps, holding step
    # names as strings or bare names, is the program's declared chain.
    for Stmt in Tree.body:
        if not isinstance(Stmt, ast.Assign):
            continue
        if not any(isinstance(T, ast.Name) and "STEP" in T.id.upper()
                   for T in Stmt.targets):
            continue
        if not isinstance(Stmt.value, (ast.List, ast.Tuple)):
            continue
        Chain = []
        for Elt in Stmt.value.elts:
            if isinstance(Elt, ast.Constant) and \
                    isinstance(Elt.value, str):
                Chain.append((Elt.value, Elt.lineno))
            elif isinstance(Elt, ast.Name):
                Chain.append((Elt.id, Elt.lineno))
        if Chain:
            return Chain
    return None


def Structure_Leg(Program):
    # Static structure, from the code itself. Every bare name the
    # program calls must resolve - defined in the program, imported,
    # or a builtin. Where the program works in steps (a declared step
    # list, or the entry sequence's ordered calls, through a single
    # dispatcher when the entry calls one), the chain must be whole:
    # every step it names exists, every step is reachable from the
    # entry point, the entry reaches the final step, no step sharing
    # the chain's naming stands dead, and every hand-off between
    # steps matches the receiving step's own parameters.
    with open(Program, "r", encoding="utf-8") as Handle:
        Tree = ast.parse(Handle.read())
    Names, Funcs = Defined_Names(Tree)
    Findings = []

    def Add(Name, Detail, Line):
        Findings.append({"kind": "structure", "name": Name,
                         "verdict": "STRUCTURE_FAIL",
                         "location": Program + ":" + str(Line),
                         "repro": "", "detail": Detail})

    for Node in ast.walk(Tree):
        if isinstance(Node, ast.Call) and \
                isinstance(Node.func, ast.Name):
            Called = Node.func.id
            if Called not in Names:
                Add("unresolved_call",
                    "calls " + Called + " which is never defined, "
                    "imported, or a builtin", Node.lineno)
            elif Called in Funcs:
                Issue = Handoff_Issue(Node, Funcs[Called])
                if Issue:
                    Add("handoff_mismatch",
                        "the call to " + Called + " " + Issue,
                        Node.lineno)

    Edges = {}
    for FName, FNode in Funcs.items():
        Edges[FName] = {C.func.id for C in Ordered_Calls(FNode)
                        if C.func.id in Funcs}
    Entries = [C for C in Entry_Calls(Tree) if C.func.id in Funcs]
    Reachable = set()
    Frontier = [C.func.id for C in Entries]
    while Frontier:
        Next = Frontier.pop()
        if Next in Reachable:
            continue
        Reachable.add(Next)
        Frontier.extend(Edges.get(Next, set()))

    Chain = Declared_Steps(Tree)
    if Chain is None:
        if len(Entries) == 1:
            Chain = [(C.func.id, C.lineno)
                     for C in Ordered_Calls(Funcs[Entries[0].func.id])
                     if C.func.id in Funcs]
        else:
            Chain = [(C.func.id, C.lineno) for C in Entries]
    for Step_Name, Line in Chain:
        if Step_Name not in Funcs:
            Add("missing_step",
                "the chain names step " + Step_Name +
                " which does not exist", Line)
        elif Step_Name not in Reachable:
            Add("unreachable_step",
                "step " + Step_Name + " stands in the chain but the "
                "entry point never reaches it", Line)
    if len(Chain) >= 2:
        Prefix = os.path.commonprefix([N for N, _L in Chain])
        Prefix = Prefix[:Prefix.rfind("_") + 1] if "_" in Prefix else ""
        if Prefix:
            In_Chain = {N for N, _L in Chain}
            for FName, FNode in Funcs.items():
                if FName.startswith(Prefix) and \
                        FName not in In_Chain and \
                        FName not in Reachable:
                    Add("dead_step",
                        "step " + FName + " is defined but the chain "
                        "never reaches it", FNode.lineno)
    return (FAIL if Findings else PASS), Findings


def Dependency_Leg(Program):
    # Every import resolves - to the standard library, to a module
    # shipping beside the target, or to one the interpreter itself
    # finds - and every relative file the code names stands beside
    # the target. Absolute paths name resources on the machine the
    # target will run on; they are counted in the record and never
    # judged here.
    with open(Program, "r", encoding="utf-8") as Handle:
        Tree = ast.parse(Handle.read())
    Home = os.path.dirname(os.path.abspath(Program))
    Findings = []
    External = [0]

    def Add(Name, Detail, Line):
        Findings.append({"kind": "dependency", "name": Name,
                         "verdict": "LEG_FAIL",
                         "location": Program + ":" + str(Line),
                         "repro": "", "detail": Detail})

    def Resolves(Module):
        Top = Module.split(".")[0]
        if Top in sys.stdlib_module_names:
            return True
        if os.path.exists(os.path.join(Home, Top + ".py")) or \
                os.path.exists(os.path.join(Home, Top, "__init__.py")):
            return True
        try:
            return importlib.util.find_spec(Top) is not None
        except (ImportError, ValueError):
            return False

    for Node in ast.walk(Tree):
        if isinstance(Node, ast.Import):
            for Alias in Node.names:
                if not Resolves(Alias.name):
                    Add("unresolved_import",
                        "imports " + Alias.name +
                        " which resolves nowhere", Node.lineno)
        elif isinstance(Node, ast.ImportFrom):
            if Node.level:
                continue  # a relative import ships with its package
            if Node.module and not Resolves(Node.module):
                Add("unresolved_import",
                    "imports from " + Node.module +
                    " which resolves nowhere", Node.lineno)
        elif isinstance(Node, ast.Constant) and \
                isinstance(Node.value, str):
            Value = Node.value
            if re.match(r"^[A-Za-z]:[\\/]", Value) or \
                    Value.startswith("/"):
                External[0] += 1
                continue
            if "://" in Value:
                continue
            Base = re.split(r"[/\\]", Value)[-1]
            Ext = os.path.splitext(Base)[1].lower()
            if ("/" in Value or "\\" in Value) and Ext in (
                    ".py", ".json", ".txt", ".db", ".bat", ".sh",
                    ".sql", ".csv", ".html", ".xml"):
                if not os.path.exists(os.path.join(Home, Value)):
                    Add("missing_resource",
                        "names the file " + Value + " which does not "
                        "stand beside the target", Node.lineno)
    Detail = ""
    if External[0]:
        Detail = str(External[0]) + \
            " absolute path(s) named, not judged here"
    return (FAIL if Findings else PASS), Findings, Detail


# The FORMAT leg's tables. FORMAT_FILLER holds the words that can
# never name an origin on their own; FORMAT_VAGUE holds the whole
# origins too vague to stand as a source; FORMAT_MARKERS maps a
# file extension to the whole-line comment marker its language
# details with, for the languages the line-based walk covers.
FORMAT_FILLER = {"the", "a", "an", "this", "that", "it", "its",
                 "my", "some", "any", "above", "internet", "code",
                 "from", "here", "there"}
FORMAT_VAGUE = {"", "unknown", "n/a", "none", "original work",
                "the internet", "online", "web", "somewhere",
                "me", "ai"}
FORMAT_MARKERS = {".sh": "#", ".ps1": "#", ".js": "//",
                  ".bat": "REM", ".cmd": "REM"}


def Format_Source_Named(Comment_Text):
    # Judges one detail line's text (its comment marker already
    # stripped): the line names a source when it carries "Source:"
    # followed by a named origin. The accepted shapes, from the
    # source-marks law: the word Duke or Sarah (the estate's own
    # authors - original work); a token carrying a digit (a
    # versioned or numbered origin); a token carrying ".", "_" or
    # "/" (a file, project, or path-shaped name); or a capitalized
    # name word that is not a filler word. Anything vaguer - no
    # "Source:" at all, or filler alone ("the code above", "the
    # internet", "original work" with no author named) - is not
    # a source, and the detail does not pass.
    Match = re.search(r"\bsource\s*:\s*(\S.*)$", Comment_Text,
                      re.IGNORECASE)
    if not Match:
        return False
    Origin = Match.group(1).strip()
    if Origin.lower().strip(" .,;") in FORMAT_VAGUE:
        return False
    if re.search(r"\b(Duke|Sarah)\b", Origin):
        return True
    for Token in re.findall(r"[^\s,;()]+", Origin):
        if any(Char.isdigit() for Char in Token):
            return True
        if "." in Token or "_" in Token or "/" in Token:
            return True
    for Word in re.findall(r"[A-Za-z]+", Origin):
        if Word[0].isupper() and len(Word) >= 2 and \
                Word.lower() not in FORMAT_FILLER:
            return True
    return False


def Format_Judge(Program, Statements, Comments):
    # Walks the walked units in line order under the format's
    # stated rules: a code unit's detail line stands immediately
    # after the unit's last line; blank lines may stand between a
    # detail line and the next code unit, never between a code
    # unit and its detail. Statements is a list of (first line,
    # last line); Comments maps a standalone comment line to its
    # text, the header block already lifted out by the caller.
    Findings = []

    def Add(Name, Line, Detail):
        Findings.append({"kind": "format", "name": Name,
                         "verdict": "LEG_FAIL",
                         "location": Program + ":" + str(Line),
                         "repro": "", "detail": Detail})

    Events = []
    for First, Last in Statements:
        Events.append((Last, "code", First))
    for Line, Text in Comments.items():
        Events.append((Line, "detail", Text))
    Events.sort(key=lambda Event: Event[0])
    Pending = None
    for Line, Kind, Data in Events:
        if Kind == "code":
            if Pending is not None:
                Add("missing_detail", Pending[1],
                    "the code at line " + str(Pending[0]) +
                    " has no detail line after it")
            Pending = (Data, Line)
        else:
            if Pending is not None and Line == Pending[1] + 1:
                if not Format_Source_Named(Data):
                    Add("detail_without_source", Line,
                        "the detail line carries no source")
                Pending = None
            else:
                Add("orphan_detail", Line,
                    "a detail line stands with no code line "
                    "before it")
    if Pending is not None:
        Add("missing_detail", Pending[1],
            "the code at line " + str(Pending[0]) +
            " has no detail line after it")
    return Findings


def Format_Walk_Python(Source):
    # The Python walk, over the interpreter's own token stream, so
    # strings, brackets, and continuations are judged as the
    # interpreter sees them. A statement is one logical line; its
    # span runs from its first token's line to its closing line.
    # Comment tokens are returned whole; the caller keeps only
    # the ones standing on no statement line (the standalone
    # lines) and lifts the header out. Returns None when the
    # token stream cannot be read.
    try:
        Tokens = list(tokenize.generate_tokens(
            io.StringIO(Source).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    Statements = []
    Comments = {}
    Start = None
    End = None
    for Token in Tokens:
        if Token.type == tokenize.COMMENT:
            Comments[Token.start[0]] = \
                Token.string.lstrip("#").strip()
        elif Token.type == tokenize.NEWLINE:
            if Start is not None:
                Statements.append((Start, End))
                Start = None
                End = None
        elif Token.type in (tokenize.NL, tokenize.INDENT,
                            tokenize.DEDENT, tokenize.ENDMARKER,
                            tokenize.ENCODING):
            continue
        else:
            if Start is None:
                Start = Token.start[0]
            End = Token.end[0]
    return Statements, Comments


def Format_Walk_Lines(Lines, Marker, Continue):
    # The line-based walk for the languages whose comment form is
    # a whole-line marker (shell and PowerShell #, JavaScript //,
    # batch REM). Each physical line is one unit, except a shell
    # statement continued by a trailing backslash (Continue).
    # A trailing comment on a code line is not a detail line -
    # the detail stands on its own line. Strings and bracket
    # continuations are not tracked at this level; the build
    # note names that limit.
    def Is_Comment(Raw):
        Text = Raw.strip()
        if Marker == "REM":
            Upper = Text.upper()
            return Upper == "REM" or Upper.startswith("REM ")
        return Text.startswith(Marker)

    def Comment_Text(Raw):
        Text = Raw.strip()
        if Marker == "REM":
            return Text[3:].strip()
        return Text[len(Marker):].strip()

    Statements = []
    Comments = {}
    Start = None
    for Number, Raw in enumerate(Lines, 1):
        if Is_Comment(Raw):
            if Start is None:
                Comments[Number] = Comment_Text(Raw)
            continue
        if not Raw.strip():
            continue
        if Start is None:
            Start = Number
        if Continue and Raw.rstrip().endswith("\\"):
            continue
        Statements.append((Start, Number))
        Start = None
    if Start is not None:
        Statements.append((Start, len(Lines)))
    return Statements, Comments


def Format_Leg(Program, Spec):
    # The FORMAT leg (Solomon, 2026-12-11 19:33 EST): newly
    # authored code alternates - a line of code, then a comment
    # line detailing the code line before it, then code, then its
    # detail, through the whole file - and every detail carries
    # that code's SOURCE; without its source it does not pass.
    # The leg judges only where the spec declares the format (the
    # spec field "format" naming "code-detail-v1"): a spec that
    # does not declare it reads NOT_APPLICABLE, because existing
    # estate code keeps its form until a rewrite is ordered.
    # The header block - the comment lines standing before the
    # first code line, the shebang among them - describes the
    # file as a whole and stands outside the alternation. A
    # comment line inside a multi-line statement's span is part
    # of that statement, not a detail line. A format failure does
    # not stop the run: the findings stand and the cases still
    # run, as with DEPENDENCY.
    if not Spec.get("format"):
        return NOT_APPLICABLE, [], \
            "the spec does not declare the format"
    if Spec["format"] != "code-detail-v1":
        return NOT_APPLICABLE, [], \
            "the spec declares format " + str(Spec["format"]) + \
            "; the form this leg judges is code-detail-v1"
    Ext = os.path.splitext(Program)[1].lower()
    with open(Program, "r", encoding="utf-8") as Handle:
        Source = Handle.read()
    if Ext == ".py":
        Walked = Format_Walk_Python(Source)
        if Walked is None:
            return NOT_APPLICABLE, [], \
                "the token stream could not be read for the walk"
        Statements, Comments = Walked
        Span = set()
        for First, Last in Statements:
            Span.update(range(First, Last + 1))
        Comments = {Line: Text for Line, Text in Comments.items()
                    if Line not in Span}
    elif Ext in FORMAT_MARKERS:
        Statements, Comments = Format_Walk_Lines(
            Source.splitlines(), FORMAT_MARKERS[Ext], Ext == ".sh")
    else:
        return NOT_APPLICABLE, [], \
            "no detail-comment form stands for " + Ext + " files"
    if not Statements:
        return PASS, [], "no code lines stand in the file; " \
            "the whole file is its header"
    First = Statements[0][0]
    Comments = {Line: Text for Line, Text in Comments.items()
                if Line >= First}
    Findings = Format_Judge(Program, Statements, Comments)
    Detail = str(len(Statements)) + " code unit(s) walked"
    return (FAIL if Findings else PASS), Findings, Detail


def Traceback_Location(Err, Program):
    # The line that produced a behavior: the last traceback frame
    # standing in the target's own file. No frame there means no
    # single line carries the behavior - BEHAVIOR-ONLY, never a
    # guessed line.
    Place = "BEHAVIOR-ONLY"
    for Match in re.finditer(r'File "([^"]+)", line (\d+)', Err or ""):
        if os.path.abspath(Match.group(1)) == os.path.abspath(Program):
            Place = Program + ":" + Match.group(2)
    return Place


def Normalize_Answer(Text, Scratch):
    # The REPEAT leg's answer normalization (amended 2026-12-11 on
    # the parent ruling over the estate run 2 findings): two value
    # classes are per-run by design, and an answer comparison that
    # cannot tell them from a changed answer false-fires on honest
    # programs. Only these two classes are normalized, and only in
    # the answer text - verdict, exit code, and state always
    # compare byte-exact, and a difference that survives
    # normalization is still a finding.
    # (a) Per-run area paths: the run's own scratch area, replaced
    #     exactly; and any other absolute path under the system
    #     temporary directory, whose first component there is a
    #     per-run mkdtemp area (the estate's drivers make one per
    #     run, hand its paths to the target, and the target echoes
    #     them) - that one component is replaced, the rest of the
    #     path stands.
    # (b) Timestamp-shaped tokens in the forms the estate's
    #     programs emit: ISO date YYYY-MM-DD; ISO time HH:MM:SS
    #     with an optional fraction; the compact YYYYMMDD_HHMMSS
    #     (the estate's own strftime form); the compact run
    #     YYYYMMDDHHMMSS; and the compact date YYYYMMDD standing
    #     alone. Longest forms are replaced first so a shorter
    #     pattern never eats the head of a longer one.
    Out = Text.replace(Scratch, "<SCRATCH>")
    Temp = tempfile.gettempdir()
    Out = re.sub(re.escape(Temp) + r"[/\\][^/\\\s\"']+",
                 lambda Match: Temp + "/<RUN_AREA>", Out)
    Out = re.sub(r"(?<!\d)\d{8}_\d{6}(?!\d)", "<STAMP>", Out)
    Out = re.sub(r"(?<!\d)\d{14}(?!\d)", "<STAMP>", Out)
    Out = re.sub(r"\d{4}-\d{2}-\d{2}", "<STAMP>", Out)
    Out = re.sub(r"\d{2}:\d{2}:\d{2}(\.\d+)?", "<STAMP>", Out)
    Out = re.sub(r"(?<!\d)\d{8}(?!\d)", "<STAMP>", Out)
    return Out


def Repeat_Leg(Spec, Err_Dir):
    # Every valid case, run twice in one scratch area: the verdict,
    # the answer, and the state must stand identical after the second
    # run. The answer is compared after Normalize_Answer (the
    # 2026-12-11 amendment: per-run paths and timestamp-shaped
    # tokens are per-run by design); the verdict and the state
    # compare byte-exact. A second run that changes the outcome
    # past normalization is a finding.
    Findings = []
    for Case in Spec["valid_cases"]:
        Scratch = Prep_Scratch(Spec)
        First = Run_Case(Spec, "battery", Case["name"], Case["input"],
                         Err_Dir, Case, Scratch)
        Second = Run_Case(Spec, "battery", Case["name"], Case["input"],
                          Err_Dir, Case, Scratch)
        Changed = []
        if First["verdict"] != Second["verdict"]:
            Changed.append("verdict")
        if Normalize_Answer(First["_out"], Scratch) != \
                Normalize_Answer(Second["_out"], Scratch):
            Changed.append("answer")
        if First["_state"] != Second["_state"]:
            Changed.append("state")
        if Changed:
            Findings.append({
                "kind": "repeat", "name": "repeat_" + Case["name"],
                "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
                "repro": Case["input"],
                "detail": "the second identical run changed the " +
                          ", ".join(Changed)})
    return (FAIL if Findings else PASS), Findings


def State_Recovery_Legs(Spec, Err_Dir, Fuzz_List):
    # One seeded session: a valid case lays down state, then the fuzz
    # cases run against it. STATE-SAFETY: a failing case (crash,
    # hang, or refusal) must leave the state byte-identical to before
    # it ran - a partial write on failure is a finding. RECOVERY:
    # after every crash, the seed case must still pass - a program
    # wedged by its own failure is a finding.
    SS_Findings = []
    Rec_Findings = []
    if not Spec["valid_cases"]:
        return PASS, SS_Findings, "no valid case to seed with", \
            PASS, Rec_Findings, "no valid case to seed with"
    Seed = Spec["valid_cases"][0]
    Scratch = Prep_Scratch(Spec)
    Run_Case(Spec, "battery", Seed["name"], Seed["input"], Err_Dir,
             Seed, Scratch)
    Fail_Seen = [0]
    Crash_Seen = [0]
    for Kind, Name, Text in Fuzz_List:
        if Kind != "fuzz":
            continue
        Before = Snapshot_Dir(Scratch)
        Rec = Run_Case(Spec, Kind, Name, Text, Err_Dir, None, Scratch)
        After = Snapshot_Dir(Scratch)
        if Rec["verdict"] in (CRASH, HUNG, REFUSED):
            Fail_Seen[0] += 1
            if After != Before:
                SS_Findings.append({
                    "kind": "state_safety",
                    "name": "state_safety_" + Name,
                    "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
                    "repro": Text,
                    "detail": "the failing case " + Name +
                              " left the scratch state changed"})
        if Rec["verdict"] == CRASH:
            Crash_Seen[0] += 1
            Probe = Run_Case(Spec, "battery", Seed["name"],
                             Seed["input"], Err_Dir, Seed, Scratch)
            if Probe["verdict"] != PASS:
                Rec_Findings.append({
                    "kind": "recovery",
                    "name": "recovery_after_" + Name,
                    "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
                    "repro": Text,
                    "detail": "after the crash on " + Name +
                              " the seed case no longer passes"})
    SS_Detail = "" if Fail_Seen[0] else "no failing case stood"
    Rec_Detail = "" if Crash_Seen[0] else "no crash case stood"
    return (FAIL if SS_Findings else PASS), SS_Findings, SS_Detail, \
        (FAIL if Rec_Findings else PASS), Rec_Findings, Rec_Detail


def Honest_Leg(Spec, Err_Dir):
    # Every case the spec names as an error case must fail loudly: a
    # nonzero exit, error words in its error stream, or an error
    # named in its output. An error case that exits 0 in silence is a
    # false success, and one that hangs is a finding of its own.
    Cases = Spec.get("error_cases") or []
    if not Cases:
        return NOT_APPLICABLE, [], "no error cases named in the spec"
    Findings = []
    for Case in Cases:
        Rec = Run_Case(Spec, "fuzz", "honest_" + Case["name"],
                       Case["input"], Err_Dir, None, Prep_Scratch(Spec))
        if Rec["verdict"] == HUNG:
            Findings.append({
                "kind": "honest_failure",
                "name": "honest_failure_" + Case["name"],
                "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
                "repro": Case["input"],
                "detail": "the error case " + Case["name"] + " hung"})
            continue
        Loud = Rec["exit"] not in (0, None) or \
            bool(Rec["_err"].strip()) or \
            re.search(r"error|fail|refus|invalid|denied",
                      Rec["_out"], re.IGNORECASE)
        if not Loud:
            Findings.append({
                "kind": "honest_failure",
                "name": "honest_failure_" + Case["name"],
                "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
                "repro": Case["input"],
                "detail": "the error case " + Case["name"] +
                          " exited 0 in silence"})
    return (FAIL if Findings else PASS), Findings, ""


def Run_Pair(Spec, Case, Scratch):
    # Two simultaneous invocations of one case against one scratch
    # area. Returns the two (exit, stdout, stderr, hung) tuples.
    Text = Case["input"]
    Data = Text.encode("utf-8")
    Procs = []
    Tmp_Paths = []
    for _Index in range(2):
        Args = [sys.executable, Spec["_program"]]
        if Spec["road"] == "argv":
            Args.append(Text)
        elif Spec["road"] == "files":
            Fd, Tmp_Path = tempfile.mkstemp(prefix="fuzzbattery_pair_")
            with os.fdopen(Fd, "wb") as Handle:
                Handle.write(Data)
            Tmp_Paths.append(Tmp_Path)
            Args.append(Tmp_Path)
        Procs.append(subprocess.Popen(
            Args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, cwd=Scratch))
    Results = []
    for Proc in Procs:
        try:
            Out, Err = Proc.communicate(
                input=Data if Spec["road"] == "stdin" else None,
                timeout=Spec["_timeout"])
            Results.append((Proc.returncode,
                            Out.decode("utf-8", "replace"),
                            Err.decode("utf-8", "replace"), False))
        except subprocess.TimeoutExpired:
            Proc.kill()
            Out, Err = Proc.communicate()
            Results.append((None, Out.decode("utf-8", "replace"),
                            Err.decode("utf-8", "replace"), True))
    for Tmp_Path in Tmp_Paths:
        if os.path.exists(Tmp_Path):
            os.remove(Tmp_Path)
    return Results


def Concurrency_Leg(Spec, Err_Dir, Stateful):
    # Where the target keeps state: two simultaneous runs of the
    # first valid case against one scratch area must both hold their
    # verdicts, and the state they leave must equal the state two
    # sequential runs leave - anything else is corruption. Where the
    # target keeps no state, the leg does not apply.
    if not Stateful:
        return NOT_APPLICABLE, [], \
            "the target keeps no state in its scratch area"
    if not Spec["valid_cases"]:
        return NOT_APPLICABLE, [], "no valid case to run"
    Case = Spec["valid_cases"][0]
    Base = Prep_Scratch(Spec)
    Run_Case(Spec, "battery", Case["name"], Case["input"], Err_Dir,
             Case, Base)
    Run_Case(Spec, "battery", Case["name"], Case["input"], Err_Dir,
             Case, Base)
    Base_State = Snapshot_Dir(Base)
    Shared = Prep_Scratch(Spec)
    Results = Run_Pair(Spec, Case, Shared)
    Findings = []
    for Exit, Out, Err, Hung in Results:
        if Judge_Battery(Exit, Out, Err, Hung, Case) != PASS:
            Findings.append({
                "kind": "concurrency", "name": "concurrency_verdict",
                "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
                "repro": Case["input"],
                "detail": "a simultaneous run did not hold its "
                          "verdict"})
            break
    if Snapshot_Dir(Shared) != Base_State:
        Findings.append({
            "kind": "concurrency", "name": "concurrency_state",
            "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
            "repro": Case["input"],
            "detail": "two simultaneous runs left state the two "
                      "sequential runs did not"})
    return (FAIL if Findings else PASS), Findings, ""


def Performance_Leg(Records):
    # A smoke bound from the target's own times: a valid case slower
    # than the greater of ten times the median valid-case time and
    # the median plus one second is flagged. The bound and its basis
    # stand in the record. A smoke bound, not a benchmark.
    Times = [Rec["seconds"] for Rec in Records
             if Rec["kind"] == "battery"]
    if not Times:
        return NOT_APPLICABLE, [], "no valid case was timed"
    Median = statistics.median(Times)
    Bound = max(10 * Median, Median + 1.0)
    Findings = []
    for Rec in Records:
        if Rec["kind"] == "battery" and Rec["seconds"] > Bound:
            Findings.append({
                "kind": "performance",
                "name": "performance_" + Rec["name"],
                "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
                "repro": Rec["input"],
                "detail": "the case took " + str(Rec["seconds"]) +
                          "s against the bound of " +
                          str(round(Bound, 3)) + "s"})
    Detail = "bound " + str(round(Bound, 3)) + \
        "s = the greater of 10x the median valid-case time (" + \
        str(Median) + "s) and the median plus 1s"
    return (FAIL if Findings else PASS), Findings, Detail


def Config_Leg(Spec, Err_Dir):
    # Where the target reads configuration: a missing configuration
    # and a malformed configuration must each draw a named refusal -
    # never a traceback, and never a silent default that runs on as
    # if the configuration stood. Where no configuration stands in
    # the spec, the leg does not apply.
    if not Spec.get("config_file"):
        return NOT_APPLICABLE, [], \
            "no configuration named in the spec"
    if not Spec["valid_cases"]:
        return NOT_APPLICABLE, [], "no valid case to run"
    Case = Spec["valid_cases"][0]
    Findings = []
    for Mode, Label in (("none", "missing"), ("bad", "malformed")):
        Rec = Run_Case(Spec, "fuzz", "config_" + Label, Case["input"],
                       Err_Dir, None, Prep_Scratch(Spec, Mode))
        Named = Rec["exit"] not in (0, None) or \
            bool(Rec["_err"].strip()) or \
            re.search(r"error|fail|refus|invalid|missing|config",
                      Rec["_out"], re.IGNORECASE)
        if "Traceback" in Rec["_err"] or not Named:
            Findings.append({
                "kind": "config", "name": "config_" + Label,
                "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
                "repro": "",
                "detail": "a " + Label + " configuration did not "
                          "draw a named refusal"})
    return (FAIL if Findings else PASS), Findings, ""


def Golden_Leg(Spec, Records):
    # The value-snapshot check, translated from Playwright's
    # toMatchSnapshot: where a valid case carries a full-output
    # baseline (its expect_output), the target's whole output must
    # stand byte-identical to it - not merely contain fragments. A
    # drift is a finding naming the first differing output line.
    # The --update-baselines mode rewrites the baselines from a run,
    # as --update-snapshots does; without a baseline the leg does
    # not apply.
    Findings = []
    Carried = 0
    for Rec in Records:
        if Rec["kind"] != "battery":
            continue
        Case = Rec.get("_case") or {}
        if "expect_output" not in Case:
            continue
        Carried += 1
        Expected = Case["expect_output"]
        Actual = Rec["_out"]
        if Actual == Expected:
            continue
        Exp_Lines = Expected.split("\n")
        Act_Lines = Actual.split("\n")
        Spot = "the outputs differ in length (" + \
            str(len(Exp_Lines)) + " vs " + str(len(Act_Lines)) + \
            " lines)"
        for Index in range(min(len(Exp_Lines), len(Act_Lines))):
            if Exp_Lines[Index] != Act_Lines[Index]:
                Spot = "output line " + str(Index + 1) + \
                    ": baseline " + repr(Exp_Lines[Index])[:80] + \
                    " vs actual " + repr(Act_Lines[Index])[:80]
                break
        Findings.append({
            "kind": "golden", "name": "golden_" + Rec["name"],
            "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
            "repro": Rec["input"],
            "detail": "the full output drifted from its baseline - " +
                      Spot})
    if not Carried:
        return NOT_APPLICABLE, [], \
            "no valid case carries a full-output baseline"
    return (FAIL if Findings else PASS), Findings, \
        str(Carried) + " baseline(s) compared byte for byte"


def Flaky_Leg(Spec, Err_Dir, Records, Fuzz_List):
    # The retries and flakiness check, translated: Playwright
    # retries a failed test and reports a later pass as FLAKY, never
    # as a clean pass - and its documentation names shared state and
    # order dependence between tests as a root cause of flakiness.
    # Here the whole case set runs a second time as one suite: a
    # single shared session, in reverse order. Any case whose
    # verdict changes between the isolated first pass and the suite
    # pass is a finding - its verdict depends on what ran before it,
    # so it is not stable, whatever either pass read.
    First = {}
    for Rec in Records:
        First[(Rec["kind"], Rec["name"])] = Rec["verdict"]
    Findings = []

    def Compare(Kind, Name, Second_Verdict, Text):
        Before = First.get((Kind, Name))
        if Before is not None and Second_Verdict != Before:
            Findings.append({
                "kind": "flaky", "name": "flaky_" + Name,
                "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
                "repro": Text,
                "detail": "case " + Name + " read " + Before +
                          " in isolation and " + Second_Verdict +
                          " in the shared suite pass - the verdict "
                          "depends on what ran before it"})

    Sequence = []
    for Case in Spec["valid_cases"]:
        Sequence.append(("battery", Case["name"], Case["input"], Case))
    for Kind, Name, Text in Fuzz_List:
        Sequence.append((Kind, Name, Text, None))
    Scratch = Prep_Scratch(Spec)
    for Kind, Name, Text, Case in reversed(Sequence):
        if Kind == "fuzz_missing":
            Rec = Run_Missing_File(Spec, Err_Dir)
        else:
            Rec = Run_Case(Spec, Kind, Name, Text, Err_Dir, Case,
                           Scratch)
        Compare(Kind, Name, Rec["verdict"], Text)
    Detail = str(len(First)) + " case(s) re-run as one shared " + \
        "suite, in reverse order"
    return (FAIL if Findings else PASS), Findings, Detail


def Standing_Interpreters():
    # Every Python interpreter standing on this machine: the running
    # one, plus each versioned python3.N binary in the bin folders.
    # The MATRIX leg runs under each - the local form of the Actions
    # and Playwright project matrix.
    Found = {}
    Candidates = [sys.executable]
    for Folder in ("/usr/bin", "/usr/local/bin"):
        if not os.path.isdir(Folder):
            continue
        for Name in sorted(os.listdir(Folder)):
            if re.fullmatch(r"python3\.\d+", Name):
                Candidates.append(os.path.join(Folder, Name))
    for Path in Candidates:
        try:
            Real = os.path.realpath(Path)
            if Real in Found or not os.access(Path, os.X_OK):
                continue
            Done = subprocess.run([Path, "--version"],
                                  capture_output=True, timeout=10)
            Label = (Done.stdout or Done.stderr).decode(
                "utf-8", "replace").strip()
            Found[Real] = (Label or Path, Path)
        except (OSError, subprocess.TimeoutExpired):
            continue
    return sorted(Found.values())


def Matrix_Leg(Spec, Err_Dir):
    # The matrix check, translated: the valid cases run under every
    # Python interpreter standing on this machine, and the seed case
    # under shifted timezones (the local axis of Playwright's locale
    # and timezone emulation). A case whose verdict changes across
    # the matrix is environment-sensitive - a finding. Where only
    # one interpreter stands, the matrix is that one, and the record
    # names it; the leg never invents a version that does not stand.
    if not Spec["valid_cases"]:
        return NOT_APPLICABLE, [], "no valid case to run"
    Findings = []
    Interps = Standing_Interpreters()
    Primary = os.path.realpath(sys.executable)
    Base_Verdicts = {}
    for Case in Spec["valid_cases"]:
        Rec = Run_Case(Spec, "battery", Case["name"], Case["input"],
                       Err_Dir, Case)
        Base_Verdicts[Case["name"]] = Rec["verdict"]
    for Label, Path in Interps:
        if os.path.realpath(Path) == Primary:
            continue
        for Case in Spec["valid_cases"]:
            Rec = Run_Case(Spec, "battery", Case["name"], Case["input"],
                           Err_Dir, Case, Interp=Path)
            if Rec["verdict"] != Base_Verdicts[Case["name"]]:
                Findings.append({
                    "kind": "matrix",
                    "name": "matrix_" + Case["name"],
                    "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
                    "repro": Case["input"],
                    "detail": "case " + Case["name"] + " read " +
                              Base_Verdicts[Case["name"]] +
                              " under the running interpreter and " +
                              Rec["verdict"] + " under " + Label})
    Seed = Spec["valid_cases"][0]
    for Zone in ("UTC", "Pacific/Kiritimati"):
        Env = dict(os.environ)
        Env["TZ"] = Zone
        Rec = Run_Case(Spec, "battery", Seed["name"], Seed["input"],
                       Err_Dir, Seed, Env=Env)
        if Rec["verdict"] != Base_Verdicts[Seed["name"]]:
            Findings.append({
                "kind": "matrix", "name": "matrix_timezone_" + Zone,
                "verdict": "LEG_FAIL", "location": "BEHAVIOR-ONLY",
                "repro": Seed["input"],
                "detail": "the seed case read " +
                          Base_Verdicts[Seed["name"]] +
                          " in the machine's timezone and " +
                          Rec["verdict"] + " under TZ=" + Zone})
    Labels = ", ".join(Label for Label, _Path in Interps)
    Detail = "interpreters standing: " + Labels + \
        "; timezones probed: UTC, Pacific/Kiritimati"
    return (FAIL if Findings else PASS), Findings, Detail


def Write_Evidence(Spec, Program, Out_Dir, Findings, Records):
    # The trace, translated: on any finding, the record preserves an
    # evidence bundle per finding - the failing input, the captured
    # output and error streams where the producing run stands, the
    # exact command the case ran under, and the run's own numbers.
    # Retained on failure only, as Playwright's retain-on-failure:
    # a clean run leaves no bundles. Each finding gains the bundle's
    # path for the report.
    if not Findings:
        return
    Root = os.path.join(Out_Dir, "Evidence")
    os.makedirs(Root, exist_ok=True)
    By_Key = {}
    for Rec in Records:
        By_Key[(Rec["kind"], Rec["name"])] = Rec
    Command = "interpreter: " + sys.executable + "\n" + \
        "program: " + Program + "\n" + \
        "road: " + Spec["road"] + "\n" + \
        "timeout_seconds: " + str(Spec["_timeout"]) + "\n" + \
        "delivery: the case input reaches the program by the " + \
        Spec["road"] + " road, run from a fresh scratch area\n"
    for Index, Find in enumerate(Findings):
        Safe = re.sub(r"[^A-Za-z0-9]+", "_",
                      Find["kind"] + "_" + Find["name"]).strip("_")
        Bundle = os.path.join(Root, "%02d_%s" % (Index + 1, Safe))
        os.makedirs(Bundle, exist_ok=True)
        Head = "FINDING " + Find["kind"] + "/" + Find["name"] + " " + \
            Find["verdict"] + " LOCATION " + Find["location"]
        if Find.get("detail"):
            Head += " DETAIL " + Find["detail"]
        with open(os.path.join(Bundle, "finding.txt"), "w",
                  encoding="utf-8") as Handle:
            Handle.write(Head + "\n")
        with open(os.path.join(Bundle, "input.txt"), "w",
                  encoding="utf-8") as Handle:
            Handle.write(Find.get("repro") or "")
        with open(os.path.join(Bundle, "command.txt"), "w",
                  encoding="utf-8") as Handle:
            Handle.write(Command)
        Rec = By_Key.get((Find["kind"], Find["name"]))
        if Rec is not None:
            with open(os.path.join(Bundle, "stdout.txt"), "w",
                      encoding="utf-8") as Handle:
                Handle.write(Rec.get("_out", ""))
            with open(os.path.join(Bundle, "stderr.txt"), "w",
                      encoding="utf-8") as Handle:
                Handle.write(Rec.get("_err", ""))
            with open(os.path.join(Bundle, "meta.txt"), "w",
                      encoding="utf-8") as Handle:
                Handle.write("exit: " + str(Rec.get("exit")) + "\n" +
                             "seconds: " + str(Rec.get("seconds")) +
                             "\n" + "first-pass verdict: " +
                             str(Rec.get("verdict")) + "\n")
        Find["evidence"] = Bundle


def Write_Report(Spec, Program, Out_Dir, Legs, Records, Checker_Line,
                 Findings, Verdict):
    # Writes the one analysis record for a run and prints its shape.
    # Every finding carries its location - the exact file and line
    # that produced it, or BEHAVIOR-ONLY where no single line carries
    # it - so the record names the one line to retrieve, work, and
    # put back, never a region or a whole file.
    Stamp = time.strftime("%Y%m%d_%H%M%S")
    Safe = re.sub(r"[^A-Za-z0-9]+", "_", Spec["target_name"]).strip("_")
    Report_Path = os.path.join(
        Out_Dir, "Analysis_" + Safe + "_" + Stamp + ".TXT")
    Lines = ["FUZZ BATTERY ANALYSIS - " + Spec["target_name"],
             "Program: " + Program, "Road: " + Spec["road"],
             "Target type: " + str(Spec.get("type") or
                                   "not named in the spec"),
             "Timeout per case (s): " + str(Spec["_timeout"]),
             Checker_Line]
    for Name, Leg_Verdict, Detail in Legs:
        Line = "LEG " + Name + ": " + Leg_Verdict
        if Detail:
            Line += " (" + Detail + ")"
        Lines.append(Line)
    Lines.append("Cases run: " + str(len(Records)))
    Lines.append("")
    for Rec in Records:
        Lines.append("CASE " + Rec["kind"] + "/" + Rec["name"] +
                     " VERDICT " + Rec["verdict"] + " exit=" +
                     str(Rec["exit"]) + " time=" + str(Rec["seconds"])
                     + "s")
    Lines.append("")
    if Findings:
        Lines.append("FINDINGS: " + str(len(Findings)))
        for Find in Findings:
            Line = "FINDING " + Find["kind"] + "/" + Find["name"] + \
                   " " + Find["verdict"] + " LOCATION " + \
                   Find["location"]
            if Find.get("detail"):
                Line += " DETAIL " + Find["detail"]
            Line += " MINIMAL_REPRO " + repr(Find["repro"])[:200]
            if Find.get("evidence"):
                Line += " EVIDENCE " + Find["evidence"]
            Lines.append(Line)
    else:
        Lines.append("FINDINGS: 0")
    Lines.append("BATTERY_VERDICT: " + Verdict)
    with open(Report_Path, "w", encoding="utf-8") as Handle:
        Handle.write("\n".join(Lines) + "\n")
    print("Cases run: " + str(len(Records)) +
          "  Findings: " + str(len(Findings)))
    print("BATTERY_VERDICT: " + Verdict)
    print("Report: " + Report_Path)
    return 0 if Verdict == "WITHIN_MARGIN" else 1


def Analyze(Spec_Path, Out_Dir, Update_Baselines=False):
    # Source: cure 2026-12-12, parent ruling on the self-battery
    # finding - an unusable spec (missing, unreadable, malformed)
    # ends in a named refusal, never a traceback.
    try:
        with open(Spec_Path, "r", encoding="utf-8") as Handle:
            Spec = json.load(Handle)
    except (OSError, ValueError) as Err:
        print("SPEC_REFUSED: " + str(Err), file=sys.stderr)
        return 2
    Spec_Dir = os.path.dirname(os.path.abspath(Spec_Path))
    Program = Spec["program"]
    if not os.path.isabs(Program):
        Program = os.path.join(Spec_Dir, Program)
    Spec["_program"] = Program
    Spec["_timeout"] = Spec.get("timeout_seconds", 5)
    if Out_Dir is None:
        Out_Dir = os.path.join(Spec_Dir, "Analysis")
    Err_Dir = os.path.join(Out_Dir, "Errors")
    os.makedirs(Err_Dir, exist_ok=True)

    Legs = []
    Leg_Findings = []

    def Note_Leg(Name, Verdict, Findings, Detail=""):
        Legs.append((Name, Verdict, Detail))
        Leg_Findings.extend(Findings)

    # The code-checking stage runs before any input case. A syntax
    # failure stops the run outright; a broken structure stops it
    # too - code whose chain does not hold is not ready for input.
    Ext = os.path.splitext(Program)[1].lower()
    Syn_Verdict, Syn_Findings = Syntax_Leg(Program)
    if Syn_Verdict == NOT_AVAILABLE:
        Note_Leg("SYNTAX", NOT_AVAILABLE, [],
                 "no checker stands on this machine for " + Ext +
                 " files")
    else:
        Note_Leg("SYNTAX", Syn_Verdict, Syn_Findings)
    if Syn_Verdict == FAIL:
        return Write_Report(Spec, Program, Out_Dir, Legs, [],
                            "CHECKER: not run - the syntax leg "
                            "stopped the run", Leg_Findings,
                            "SYNTAX_FAIL")
    if Ext == ".py":
        Str_Verdict, Str_Findings = Structure_Leg(Program)
        Note_Leg("STRUCTURE", Str_Verdict, Str_Findings)
        Dep_Verdict, Dep_Findings, Dep_Detail = Dependency_Leg(Program)
        Note_Leg("DEPENDENCY", Dep_Verdict, Dep_Findings, Dep_Detail)
        if Str_Verdict == FAIL:
            return Write_Report(Spec, Program, Out_Dir, Legs, [],
                                "CHECKER: not run - the structure "
                                "leg stopped the run", Leg_Findings,
                                "STRUCTURE_FAIL")
    else:
        Note_Leg("STRUCTURE", NOT_APPLICABLE, [],
                 "the static legs read Python source")
        Note_Leg("DEPENDENCY", NOT_APPLICABLE, [],
                 "the static legs read Python source")

    # The FORMAT leg closes the static span: it reads the file's
    # form, not its behavior, and judges only where the spec
    # declares the format. Its findings stand; the cases still run.
    Fmt_Verdict, Fmt_Findings, Fmt_Detail = Format_Leg(Program, Spec)
    Note_Leg("FORMAT", Fmt_Verdict, Fmt_Findings, Fmt_Detail)

    Records = []
    for Case in Spec["valid_cases"]:
        Rec = Run_Case(Spec, "battery", Case["name"], Case["input"],
                       Err_Dir, Case)
        Rec["_case"] = Case
        Records.append(Rec)
    if Update_Baselines:
        # The baseline-refresh mode, translated from Playwright's
        # --update-snapshots: each valid case's full-output baseline
        # is rewritten from this run's actual output, and the spec
        # file is saved with the new baselines standing in it.
        for Rec in Records:
            if Rec["kind"] == "battery":
                Rec["_case"]["expect_output"] = Rec["_out"]
        Saved = {Key: Value for Key, Value in Spec.items()
                 if not Key.startswith("_")}
        with open(Spec_Path, "w", encoding="utf-8") as Handle:
            json.dump(Saved, Handle, indent=2)
            Handle.write("\n")
    Fuzz_List = Fuzz_Cases(Spec)
    for Kind, Name, Text in Fuzz_List:
        if Kind == "fuzz_missing":
            Records.append(Run_Missing_File(Spec, Err_Dir))
        else:
            Records.append(Run_Case(Spec, Kind, Name, Text, Err_Dir))

    Checker_Line = "CHECKER: none named in the spec"
    Checker_Fail = False
    if Spec.get("checker"):
        Checker = Spec["checker"]
        if not os.path.isabs(Checker):
            Checker = os.path.join(Spec_Dir, Checker)
        Done = subprocess.run([sys.executable, Checker, Program],
                              capture_output=True, timeout=60)
        Checker_Fail = Done.returncode != 0
        Checker_Line = "CHECKER: " + Spec["checker"] + " exit " + \
            str(Done.returncode)

    # The behavioral legs run over the cases and their own sessions.
    Rep_Verdict, Rep_Findings = Repeat_Leg(Spec, Err_Dir)
    Note_Leg("REPEAT", Rep_Verdict, Rep_Findings)
    SS_Verdict, SS_Findings, SS_Detail, Rec_Verdict, Rec_Findings, \
        Rec_Detail = State_Recovery_Legs(Spec, Err_Dir, Fuzz_List)
    Note_Leg("STATE-SAFETY", SS_Verdict, SS_Findings, SS_Detail)
    Note_Leg("RECOVERY", Rec_Verdict, Rec_Findings, Rec_Detail)
    Hon_Verdict, Hon_Findings, Hon_Detail = Honest_Leg(Spec, Err_Dir)
    Note_Leg("HONEST-FAILURE", Hon_Verdict, Hon_Findings, Hon_Detail)
    Seeded = set()
    if Spec.get("config_file"):
        Seeded.add(Spec["config_file"])
    Seeded.update((Spec.get("seed_files") or {}).keys())
    Stateful = any(set(Rec.get("_state", {})) - Seeded
                   for Rec in Records if Rec["kind"] == "battery")
    Con_Verdict, Con_Findings, Con_Detail = Concurrency_Leg(
        Spec, Err_Dir, Stateful)
    Note_Leg("CONCURRENCY", Con_Verdict, Con_Findings, Con_Detail)
    Per_Verdict, Per_Findings, Per_Detail = Performance_Leg(Records)
    Note_Leg("PERFORMANCE", Per_Verdict, Per_Findings, Per_Detail)
    Cfg_Verdict, Cfg_Findings, Cfg_Detail = Config_Leg(Spec, Err_Dir)
    Note_Leg("CONFIG", Cfg_Verdict, Cfg_Findings, Cfg_Detail)
    Gol_Verdict, Gol_Findings, Gol_Detail = Golden_Leg(Spec, Records)
    if Update_Baselines:
        Gol_Detail = "baselines rewritten from this run " + \
            "(--update-baselines); " + Gol_Detail
    Note_Leg("GOLDEN", Gol_Verdict, Gol_Findings, Gol_Detail)
    Fla_Verdict, Fla_Findings, Fla_Detail = Flaky_Leg(
        Spec, Err_Dir, Records, Fuzz_List)
    Note_Leg("FLAKY", Fla_Verdict, Fla_Findings, Fla_Detail)
    Mat_Verdict, Mat_Findings, Mat_Detail = Matrix_Leg(Spec, Err_Dir)
    Note_Leg("MATRIX", Mat_Verdict, Mat_Findings, Mat_Detail)

    Findings = list(Leg_Findings)
    for Rec in Records:
        Bad = (Rec["kind"] == "battery" and Rec["verdict"] != PASS) or \
              (Rec["kind"] != "battery" and Rec["verdict"] in (CRASH, HUNG))
        if Bad:
            Repro = Shrink(Spec, Rec, Err_Dir)
            if Rec["verdict"] == CRASH:
                Place = Traceback_Location(Rec.get("_err", ""), Program)
            else:
                Place = "BEHAVIOR-ONLY"
            Findings.append({"kind": Rec["kind"], "name": Rec["name"],
                             "verdict": Rec["verdict"],
                             "location": Place, "repro": Repro})
    if Checker_Fail:
        Findings.append({"kind": "checker", "name": "checker",
                         "verdict": "CHECKER_FAIL",
                         "location": "BEHAVIOR-ONLY", "repro": ""})

    Write_Evidence(Spec, Program, Out_Dir, Findings, Records)

    # WITHIN_MARGIN stands only when every applicable leg is clean,
    # every valid case passes, and no fuzz finding stands.
    Verdict = "WITHIN_MARGIN" if not Findings else "FINDINGS_STAND"
    return Write_Report(Spec, Program, Out_Dir, Legs, Records,
                        Checker_Line, Findings, Verdict)


if __name__ == "__main__":
    Out = None
    Refresh = False
    Args = sys.argv[1:]
    if "--update-baselines" in Args:
        Refresh = True
        Args.remove("--update-baselines")
    if "--out" in Args:
        Pos = Args.index("--out")
        Out = Args[Pos + 1]
        Args = Args[:Pos] + Args[Pos + 2:]
    if len(Args) != 1:
        print("Usage: Fuzz_Battery_V1.PY <spec.json> [--out DIR] "
              "[--update-baselines]")
        sys.exit(2)
    sys.exit(Analyze(Args[0], Out, Refresh))
