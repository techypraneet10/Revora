"""Compatibility shim forwarding planning to revora.planning."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.planning")
