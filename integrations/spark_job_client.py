"""The box's side of the Spark job protocol for Python callers (docs/spark-protocol.md): the one
implementation is ``deploy/spark/spark_protocol.py`` (it also runs on the Sparks, so it lives with
the handler bundle and stays stdlib-only); this loads it once."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType

PATH = Path(__file__).resolve().parents[1] / "deploy" / "spark" / "spark_protocol.py"


def protocol() -> ModuleType:
    mod = sys.modules.get("spark_protocol")
    if mod is None or Path(getattr(mod, "__file__", "")).resolve() != PATH:
        spec = importlib.util.spec_from_file_location("spark_protocol", PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules["spark_protocol"] = mod
        spec.loader.exec_module(mod)
    return mod
