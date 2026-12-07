"""Compatibility shim forwarding models to revora.models."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.models")
