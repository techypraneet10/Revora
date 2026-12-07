"""Compatibility shim forwarding cli to revora.cli."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.cli")
