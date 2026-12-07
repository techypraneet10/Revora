"""Compatibility shim forwarding validate to revora.patch.validate."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.patch.validate")
