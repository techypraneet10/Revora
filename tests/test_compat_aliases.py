"""Compatibility tests for Revora canonical package/CLI and DiffSeal aliases."""

from __future__ import annotations

import subprocess

import diffseal.cli
import diffseal.config
import diffseal.worker
from revora import cli as revora_cli
from revora.config import DiffSealConfig, RevoraConfig, load_config
from revora import worker as revora_worker


def test_revora_and_diffseal_cli_help():
    r1 = subprocess.run(["revora", "--help"], capture_output=True, text=True, check=False)
    r2 = subprocess.run(["diffseal", "--help"], capture_output=True, text=True, check=False)
    assert r1.returncode == 0
    assert r2.returncode == 0
    assert "revora" in r1.stdout.lower()


def test_diffseal_package_shims_alias_revora():
    assert diffseal.cli is revora_cli
    assert diffseal.worker is revora_worker
    assert DiffSealConfig is RevoraConfig


def test_revora_and_legacy_diffseal_env_vars():
    cfg_legacy = load_config(env={"DIFFSEAL_LOG_LEVEL": "DEBUG", "DIFFSEAL_TIMEOUT_SECONDS": "45"})
    assert cfg_legacy.log_level == "DEBUG"
    assert cfg_legacy.timeout_seconds == 45

    cfg_override = load_config(
        env={
            "DIFFSEAL_LOG_LEVEL": "DEBUG",
            "REVORA_LOG_LEVEL": "WARNING",
            "DIFFSEAL_TIMEOUT_SECONDS": "45",
            "REVORA_TIMEOUT_SECONDS": "60",
        }
    )
    assert cfg_override.log_level == "WARNING"
    assert cfg_override.timeout_seconds == 60
