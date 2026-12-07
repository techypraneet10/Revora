"""Compatibility shim forwarding api to revora.api."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.api")
