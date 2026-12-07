"""Compatibility shim forwarding ops to revora.ops."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.ops")
