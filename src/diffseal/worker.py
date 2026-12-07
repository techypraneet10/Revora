"""Compatibility shim forwarding worker to revora.worker."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.worker")
