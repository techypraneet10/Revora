"""Compatibility shim forwarding adaptive to revora.adaptive."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.adaptive")
