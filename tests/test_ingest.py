"""Phase 02 Git ingestion tests: URL validation, auth, pinning, exclusions, and CLI."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

from revora import cli
from revora.config import DiffSealConfig
from revora.ingest import (
    AuthorizationError,
    IngestError,
    UrlValidationError,
    ingest_repository,
    validate_https_url,
    validate_repo_path,
)
from revora.models import RepoIngestRequest, RepoSnapshot


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _create_authored_git_fixture(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a temporary authored Git repo with c1 (benign, secret, binary, symlink) and c2."""
    repo = tmp_path / "authored_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")

    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "README.md").write_text("# Sample Fixture\n", encoding="utf-8")
    (repo / ".env").write_text("API_KEY=DIFFSEAL_TEST_SECRET_ENV_001\n", encoding="utf-8")
    (repo / "notes.txt").write_text("token=DIFFSEAL_TEST_SECRET_INLINE_002\n", encoding="utf-8")

    (repo / "assets").mkdir()
    (repo / "assets" / "logo.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x01\x02\xff")

    _git(repo, "add", "src/app.py", "README.md", ".env", "notes.txt", "assets/logo.bin")

    # Add a synthetic symlink entry pointing outside the repo without needing OS symlink privileges.
    blob_sha = _git(repo, "hash-object", "-w", "--stdin") if False else subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=str(repo),
        input="/etc/passwd",
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob_sha},escape_link")

    _git(repo, "commit", "-m", "Initial fixture commit c1")
    c1_sha = _git(repo, "rev-parse", "HEAD")

    # Advance branch to c2 and also dirty the working tree.
    (repo / "src" / "extra.py").write_text("VALUE = 42\n", encoding="utf-8")
    _git(repo, "add", "src/extra.py")
    _git(repo, "commit", "-m", "Second commit c2")
    c2_sha = _git(repo, "rev-parse", "HEAD")

    # Dirty working tree & untracked file (must never appear in pinned snapshots).
    (repo / "src" / "app.py").write_text("DIRTY WORKING TREE\n", encoding="utf-8")
    (repo / "untracked.py").write_text("UNTRACKED = True\n", encoding="utf-8")

    return repo, c1_sha, c2_sha


class _LocalFixtureTransport:
    """Test transport that clones an authored local Git repo while recording the requested URL."""

    def __init__(self, local_repo: Path) -> None:
        self.local_repo = local_repo
        self.called_urls: list[str] = []

    def fetch_to_dir(self, repo_url: str, target_dir: Path, timeout_seconds: int) -> None:
        self.called_urls.append(repo_url)
        subprocess.run(
            ["git", "clone", "--bare", str(self.local_repo), str(target_dir)],
            capture_output=True,
            timeout=timeout_seconds,
            check=True,
        )


class _SpyTransport:
    """Mock transport that records whether the transport boundary was reached."""

    def __init__(self) -> None:
        self.called = False

    def fetch_to_dir(self, repo_url: str, target_dir: Path, timeout_seconds: int) -> None:
        self.called = True
        raise RuntimeError("mock transport invoked")


def test_authorized_https_target_reaches_transport_boundary():
    config = DiffSealConfig(authorized_repos=["https://github.com/DiffSeal/Sample.git"])
    req = RepoIngestRequest(repo_url="https://GITHUB.COM:443/DiffSeal/Sample/")
    spy = _SpyTransport()

    with pytest.raises(RuntimeError, match="mock transport invoked"):
        ingest_repository(req, config, transport=spy)

    assert spy.called is True


@pytest.mark.parametrize(
    ("bad_url", "exc_type"),
    [
        ("https://github.com/DiffSeal/Unauthorized.git", AuthorizationError),
        ("https://user:secret@github.com/DiffSeal/Sample.git", UrlValidationError),
        ("http://github.com/DiffSeal/Sample.git", UrlValidationError),
        ("ssh://git@github.com/DiffSeal/Sample.git", UrlValidationError),
        ("file:///tmp/repo", UrlValidationError),
        ("https:///missing-host/repo", UrlValidationError),
        ("https://github.com/DiffSeal/Sample?token=abc", UrlValidationError),
    ],
)
def test_unauthorized_or_invalid_urls_rejected_before_transport(bad_url: str, exc_type: type[Exception]):
    config = DiffSealConfig(authorized_repos=["https://github.com/DiffSeal/Sample.git"])
    req = RepoIngestRequest(repo_url=bad_url)
    spy = _SpyTransport()

    with pytest.raises(exc_type):
        ingest_repository(req, config, transport=spy)

    assert spy.called is False


def test_url_canonicalization():
    identity, clean = validate_https_url("https://GitHub.com:443/Org/Repo.git/")
    assert identity == "https://github.com/Org/Repo"
    assert clean == "https://github.com/Org/Repo.git"


def test_path_validation_rejects_unsafe_paths():
    assert validate_repo_path("src/app.py") == "src/app.py"
    assert validate_repo_path("../escape.py") is None
    assert validate_repo_path("src/../../escape.py") is None
    assert validate_repo_path("/abs/path.py") is None
    assert validate_repo_path("src\\win.py") is None
    assert validate_repo_path("C:drive.py") is None
    assert validate_repo_path("a\x00b.py") is None
    assert validate_repo_path("./dot.py") is None


def test_revision_pinning_determinism_and_exclusions(tmp_path: Path):
    repo, c1_sha, c2_sha = _create_authored_git_fixture(tmp_path)
    assert len(c1_sha) == 40
    assert c1_sha != c2_sha

    transport = _LocalFixtureTransport(repo)
    config = DiffSealConfig(authorized_repos=["https://github.com/diffseal/fixture.git"])
    req_c1 = RepoIngestRequest(
        repo_url="https://github.com/diffseal/fixture.git",
        ref=c1_sha,
    )

    snap_a = ingest_repository(req_c1, config, transport=transport)
    snap_b = ingest_repository(req_c1, config, transport=transport)

    assert snap_a.commit_sha == c1_sha
    assert snap_a.snapshot_id == snap_b.snapshot_id
    assert snap_a.inventory == snap_b.inventory

    paths = [entry.path for entry in snap_a.inventory]
    assert paths == ["README.md", "src/app.py"]
    assert "src/extra.py" not in paths
    assert "untracked.py" not in paths
    assert ".env" not in paths
    assert "notes.txt" not in paths
    assert "assets/logo.bin" not in paths
    assert "escape_link" not in paths

    assert snap_a.excluded_counts["secret"] == 2
    assert snap_a.excluded_counts["binary"] == 1
    assert snap_a.excluded_counts["symlink_or_submodule"] == 1

    # Verify excluded secret markers never appear in serialized snapshot output.
    serialized = snap_a.model_dump_json()
    assert "DIFFSEAL_TEST_SECRET" not in serialized


def test_unresolved_ref_raises_ingest_error(tmp_path: Path):
    repo, _, _ = _create_authored_git_fixture(tmp_path)
    transport = _LocalFixtureTransport(repo)
    config = DiffSealConfig(authorized_repos=["https://github.com/diffseal/fixture.git"])
    req = RepoIngestRequest(
        repo_url="https://github.com/diffseal/fixture.git",
        ref="refs/heads/does-not-exist",
    )

    with pytest.raises(IngestError, match="Unable to resolve ref"):
        ingest_repository(req, config, transport=transport)


def test_cli_ingest_entrypoint_with_authored_fixture(tmp_path: Path, capsys):
    repo, c1_sha, _ = _create_authored_git_fixture(tmp_path)
    transport = _LocalFixtureTransport(repo)

    exit_code = cli.main(
        [
            "ingest",
            "--repo",
            "https://github.com/diffseal/fixture.git",
            "--ref",
            c1_sha,
            "--authorize",
        ],
        transport=transport,
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    snapshot = RepoSnapshot.model_validate_json(captured.out)
    assert snapshot.commit_sha == c1_sha
    assert [e.path for e in snapshot.inventory] == ["README.md", "src/app.py"]
    assert "DIFFSEAL_TEST_SECRET" not in captured.out
    assert "DIFFSEAL_TEST_SECRET" not in captured.err
    assert "snapshot_ready" in captured.err


def test_cli_ingest_rejects_unauthorized_repo_with_empty_stdout(capsys):
    spy = _SpyTransport()
    exit_code = cli.main(
        ["ingest", "--repo", "https://github.com/diffseal/unauthorized.git"],
        transport=spy,
    )
    captured = capsys.readouterr()

    assert exit_code != 0
    assert spy.called is False
    assert captured.out == ""
    assert "unauthorized_repo" in captured.err
