"""Compatibility shim forwarding config to revora.config."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.config")
