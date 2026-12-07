"""Compatibility shim forwarding patchproof to revora.patchproof."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.patchproof")
