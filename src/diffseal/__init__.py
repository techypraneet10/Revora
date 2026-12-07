"""Compatibility shim forwarding __init__ to revora."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora")
