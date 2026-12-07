"""Compatibility shim forwarding ingest to revora.ingest."""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("revora.ingest")
