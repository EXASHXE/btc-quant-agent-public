"""Build and validate portable, source-available stdlib decision rules."""

import ast
import hashlib
import inspect
import json
import subprocess
import sys
import textwrap
from pathlib import Path

from ..compute.store import atomic
from ..data.market import file_hash
from ..sdk.portable import portable


def isolated(path, core, records=()):
    if core is None:
        import importlib.util

        spec = importlib.util.find_spec("quant_core")
        if not spec:
            raise ValueError("provide quant_core V2 source")
        core = Path(spec.origin).resolve().parents[1]
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(Path(__file__).with_name("isolated.py")),
            str(path),
            str(core),
        ],
        input=json.dumps(records, allow_nan=False),
        text=True,
        capture_output=True,
        timeout=90,
        check=False,
    )
    if proc.returncode:
        raise RuntimeError(proc.stderr[-1500:])
    return json.loads(proc.stdout)


def export(strategy, output, quant_core_v2_path=None, **options):
    kernel = portable(strategy, **options)
    src = textwrap.dedent(inspect.getsource(kernel.rule))
    fn = ast.parse(src).body[0]
    if not isinstance(fn, ast.FunctionDef) or fn.decorator_list or kernel.rule.__closure__:
        raise ValueError("standalone rule required")
    for node in ast.walk(fn):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            modules = (
                [node.module] if isinstance(node, ast.ImportFrom) else [x.name for x in node.names]
            )
            if any((m or "").split(".")[0] not in sys.stdlib_module_names for m in modules):
                raise ValueError("pure stdlib required")
    fn.name = "rule"
    source = ast.unparse(fn)
    if kernel.weight_mode:
        source = (
            source.replace("def rule(", "def weights(", 1)
            + """
def rule(closes, now, position, state, params):
    symbol=params['symbol']
    weight=weights({symbol:{'close':closes}})[symbol][-1]*10000
    if abs(weight-round(weight))>1e-9:
        raise ValueError("weight cannot be represented in integral bp")
    return int(round(weight)),state
"""
        )
    digest = hashlib.sha256(source.encode()).hexdigest()
    root = Path(output)
    root.mkdir(parents=True, exist_ok=False)
    path = root / "candidate.py"
    header = f"NAME={kernel.name!r}\nSYMBOL={kernel.symbol!r}\nCLOCK={kernel.clock!r}\nPARAMS={kernel.params!r}\nRULE_HASH={digest!r}\n"
    path.write_text(header + source + "\n" + Path(__file__).with_name("adapter.py.in").read_text())
    manifest = isolated(path, quant_core_v2_path)
    for key in ("diffs", "decisions", "counts", "isolated"):
        manifest.pop(key)
    if file_hash(path) != manifest["artifact_sha256"]:
        raise ValueError("adapter digest")
    atomic(root / "candidate_manifest.json", manifest)
    return manifest
