"""Compatibility shim forwarding pg_orchestrator to revora.pg_orchestrator."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.pg_orchestrator")
