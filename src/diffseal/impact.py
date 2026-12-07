"""Compatibility shim forwarding impact to revora.impact."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.impact")
