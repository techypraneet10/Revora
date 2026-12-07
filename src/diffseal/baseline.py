"""Compatibility shim forwarding baseline to revora.baseline."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.baseline")
