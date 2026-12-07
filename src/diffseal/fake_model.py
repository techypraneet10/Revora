"""Compatibility shim forwarding fake_model to revora.fake_model."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.fake_model")
