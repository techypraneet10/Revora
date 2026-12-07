"""Compatibility shim forwarding benchmark to revora.benchmark."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.benchmark")
