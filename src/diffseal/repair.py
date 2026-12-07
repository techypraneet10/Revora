"""Compatibility shim forwarding repair to revora.repair."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.repair")
