"""Compatibility shim forwarding index to revora.index."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.index")
