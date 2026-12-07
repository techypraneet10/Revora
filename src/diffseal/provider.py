"""Compatibility shim forwarding provider to revora.provider."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.provider")
