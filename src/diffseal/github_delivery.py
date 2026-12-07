"""Compatibility shim forwarding github_delivery to revora.github_delivery."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.github_delivery")
