"""Compatibility shim forwarding apply to revora.patch.apply."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.patch.apply")
