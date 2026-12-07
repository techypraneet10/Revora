"""Compatibility shim forwarding orchestrator to revora.orchestrator."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.orchestrator")
