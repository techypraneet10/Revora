"""Focused CLI, validation, configuration, and logging tests for DiffSeal Phase 01."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from revora import cli
from revora.models import RepairResponse

VALID_FIXTURE_REQUEST = {
    "issue_id": "totals-discount-001",
    "title": "calculate_total double-counts percentage discount",
    "description": "calculate_total applies discount_pct to each line item and again to the subtotal.",
    "repo_path": "fixtures/totals-discount",
    "reproduction_command": "pytest fixtures/totals-discount/tests/test_totals.py",
    "expected_behavior": "calculate_total([{'price': 100.0, 'qty': 1}], discount_pct=10.0) returns 90.0",
}


def _run_cli(
    args: list[str],
    *,
    stdin_text: str | None = None,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-m", "revora.cli", *args],
        input=stdin_text,
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )


def _parse_stderr_logs(stderr: str) -> list[dict[str, object]]:
    lines = [line for line in stderr.strip().splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def test_cli_valid_fixture_request_is_deterministic(tmp_path: Path):
    req_file = tmp_path / "request.json"
    req_file.write_text(json.dumps(VALID_FIXTURE_REQUEST), encoding="utf-8")

    first = _run_cli(["--input", str(req_file)])
    second = _run_cli(["--input", str(req_file)])

    assert first.returncode == 0
    assert second.returncode == 0
    assert first.stdout == second.stdout

    parsed = json.loads(first.stdout)
    response = RepairResponse.model_validate(parsed)
    assert response.status == "ok"
    assert response.request_id == "totals-discount-001"
    assert response.model_provider == "fake"
    assert "subtotal" in response.patch

    logs = _parse_stderr_logs(first.stderr)
    assert any(entry.get("event") == "config_loaded" for entry in logs)
    assert any(entry.get("event") == "request_validated" for entry in logs)
    assert any(entry.get("event") == "response_ready" for entry in logs)


def test_cli_console_script_entrypoint(tmp_path: Path):
    req_file = tmp_path / "request.json"
    req_file.write_text(json.dumps(VALID_FIXTURE_REQUEST), encoding="utf-8")

    result = subprocess.run(
        ["revora", "--input", str(req_file)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    response = RepairResponse.model_validate_json(result.stdout)
    assert response.request_id == "totals-discount-001"


def test_cli_rejects_malformed_json():
    result = _run_cli(["--input", "-"], stdin_text="{not valid json")
    assert result.returncode != 0
    assert result.stdout == ""
    logs = _parse_stderr_logs(result.stderr)
    assert logs[-1]["level"] == "ERROR"
    assert logs[-1]["event"] == "malformed_json"


def test_cli_rejects_missing_required_field():
    incomplete = {k: v for k, v in VALID_FIXTURE_REQUEST.items() if k != "repo_path"}
    result = _run_cli(["--input", "-"], stdin_text=json.dumps(incomplete))
    assert result.returncode != 0
    assert result.stdout == ""
    logs = _parse_stderr_logs(result.stderr)
    assert logs[-1]["event"] == "invalid_request"
    assert "repo_path" in str(logs[-1]["message"])


def test_cli_rejects_invalid_field_type():
    bad_type = {**VALID_FIXTURE_REQUEST, "issue_id": 12345}
    result = _run_cli(["--input", "-"], stdin_text=json.dumps(bad_type))
    assert result.returncode != 0
    assert result.stdout == ""
    logs = _parse_stderr_logs(result.stderr)
    assert logs[-1]["event"] == "invalid_request"


def test_cli_rejects_blank_required_value():
    blank_title = {**VALID_FIXTURE_REQUEST, "title": "   \t\n  "}
    result = _run_cli(["--input", "-"], stdin_text=json.dumps(blank_title))
    assert result.returncode != 0
    assert result.stdout == ""
    logs = _parse_stderr_logs(result.stderr)
    assert logs[-1]["event"] == "invalid_request"
    assert "blank" in str(logs[-1]["message"]).lower()


def test_validation_runs_before_fake_model_invocation(tmp_path: Path, capsys):
    bad_req = tmp_path / "bad.json"
    bad_req.write_text(json.dumps({"issue_id": "only-id"}), encoding="utf-8")

    called = False

    def spy_model(request, config):
        nonlocal called
        called = True
        raise AssertionError("model_fn should not be called on invalid input")

    exit_code = cli.main(["--input", str(bad_req)], model_fn=spy_model)
    captured = capsys.readouterr()

    assert exit_code != 0
    assert not called
    assert captured.out == ""
    assert "invalid_request" in captured.err


def test_cli_loads_config_file_and_env_overrides(tmp_path: Path):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps({"model_name": "diffseal-fake-custom", "timeout_seconds": 45}),
        encoding="utf-8",
    )
    req_file = tmp_path / "request.json"
    req_file.write_text(json.dumps(VALID_FIXTURE_REQUEST), encoding="utf-8")

    result = _run_cli(
        ["--input", str(req_file), "--config", str(cfg_file)],
        env_overrides={"DIFFSEAL_LOG_LEVEL": "DEBUG"},
    )
    assert result.returncode == 0
    response = RepairResponse.model_validate_json(result.stdout)
    assert response.model_name == "diffseal-fake-custom"
    logs = _parse_stderr_logs(result.stderr)
    assert all(isinstance(entry, dict) for entry in logs)


def test_cli_rejects_invalid_config(tmp_path: Path):
    bad_cfg = tmp_path / "bad_config.json"
    bad_cfg.write_text(json.dumps({"timeout_seconds": -5}), encoding="utf-8")
    req_file = tmp_path / "request.json"
    req_file.write_text(json.dumps(VALID_FIXTURE_REQUEST), encoding="utf-8")

    result = _run_cli(["--input", str(req_file), "--config", str(bad_cfg)])
    assert result.returncode != 0
    assert result.stdout == ""
    logs = _parse_stderr_logs(result.stderr)
    assert logs[-1]["event"] == "invalid_config"
