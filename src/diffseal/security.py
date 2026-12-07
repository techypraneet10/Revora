"""Compatibility shim forwarding security to revora.security."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.security")
