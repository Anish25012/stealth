"""Guard the signing jobs and the packages they install."""

import re
from pathlib import Path

import pytest
import yaml

from stealth import __version__

ROOT = Path(__file__).parent.parent
WORKFLOWS = {
    path.name: path.read_text(encoding="utf-8")
    for path in sorted((ROOT / ".github/workflows").iterdir())
    if path.suffix in {".yml", ".yaml"}
}
ENVIRONMENTS = {
    "secrets.UPDATE_SIGNING_KEY": "release-signing",
    "secrets.BROKER_LIST_SIGNING_KEY": "broker-list",
}
MAIN = "github.ref == 'refs/heads/main'"


def signing_jobs():
    for filename, source in WORKFLOWS.items():
        for name, job in yaml.safe_load(source)["jobs"].items():
            text = "\n".join(
                str(step.get(field, ""))
                for step in job.get("steps", [])
                for field in ("env", "run")
            )
            secrets = [key for key in ENVIRONMENTS if key in text]
            if secrets:
                yield f"{filename}/{name}", job, secrets


def test_signing_keys_are_used_only_in_their_own_environments():
    jobs = list(signing_jobs())
    assert len(jobs) >= 3
    for name, job, secrets in jobs:
        for key in secrets:
            assert job.get("environment") == ENVIRONMENTS[key], name


@pytest.mark.parametrize("filename", WORKFLOWS)
def test_no_workflow_mentions_the_retired_broker_key(filename):
    assert not re.search(r"secrets\.BROKER_LIST_KEY\b", WORKFLOWS[filename])


def test_signing_jobs_install_only_hashed_requirements():
    for name, job, _ in signing_jobs():
        installs = []
        for step in job["steps"]:
            script = step.get("run", "").replace("\\\n", " ")
            script = re.sub(r"(?m)(?:^|\s)#.*$", "", script)
            installs.extend(re.findall(r"\bpip[ \t]+install\b[^\n;&|]*", script))
        assert installs, name
        for install in installs:
            assert "--require-hashes" in install.split(), (name, install)
            assert re.search(r"\s-r\s+tools/sign(?:-list)?-requirements\.txt(?=\s|$)", install), (
                name
            )
            assert not re.search(r"\s(?:-e|--editable)(?:\s|=|$)", install), name


@pytest.mark.parametrize(
    ("filename", "job", "guard"),
    [
        ("broker-list.yml", "publish", MAIN),
        ("test-signing.yml", "update-key", MAIN),
        ("test-signing.yml", "broker-list-key", MAIN),
        ("ci.yml", "release", "refs/tags/v"),
    ],
)
def test_signing_jobs_check_the_branch_or_tag(filename, job, guard):
    assert guard in yaml.safe_load(WORKFLOWS[filename])["jobs"][job]["if"]


def test_broker_list_publications_wait_for_each_other():
    workflow = yaml.safe_load(WORKFLOWS["broker-list.yml"])
    concurrency = workflow.get("concurrency") or workflow["jobs"]["publish"]["concurrency"]
    assert concurrency["group"]
    assert concurrency["cancel-in-progress"] is False


def test_signing_checks_are_read_only_and_never_publish():
    workflow = yaml.safe_load(WORKFLOWS["test-signing.yml"])
    assert workflow["permissions"] == {"contents": "read"}
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            assert not re.search(r"gh\s+release|upload", step.get("run", ""), re.I)


@pytest.mark.parametrize("filename", ["sign-requirements.txt", "sign-list-requirements.txt"])
def test_each_signing_requirement_has_an_exact_version_and_a_hash(filename):
    source = (ROOT / "tools" / filename).read_text(encoding="utf-8")
    lines = source.replace("\\\n", " ").splitlines()
    requirements = [line.partition("#")[0].strip() for line in lines]
    assert any(requirements)
    for requirement in filter(None, requirements):
        assert re.match(r"^[\w.-]+==[\w.+!-]+\s", requirement), requirement
        assert re.search(r"\s--hash=sha256:[0-9a-fA-F]{64}(?=\s|$)", requirement), requirement


def test_the_release_notes_and_package_are_for_this_version():
    notes = (ROOT / "packaging/release-notes.md").read_text(encoding="utf-8")
    assert f"Stealth-{__version__}-windows-setup.exe" in notes
    assert f"new in {__version__}" in notes
    assert f'\nversion = "{__version__}"\n' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "packaging/release-notes.md" in WORKFLOWS["ci.yml"]
    assert "macOS" not in notes.splitlines()[0]  # the release job adds that line with a build


def test_macos_is_optional_and_the_required_jobs_never_run_on_it():
    jobs = yaml.safe_load(WORKFLOWS["ci.yml"])["jobs"]
    for name in ("test", "package"):
        assert "macos" not in str(jobs[name]["strategy"]).lower(), name
        assert "macos" not in str(jobs[name]["runs-on"]).lower(), name
        assert not jobs[name].get("continue-on-error"), name
        assert all(not step.get("continue-on-error") for step in jobs[name]["steps"]), name
    for name in ("test-macos", "package-macos"):
        assert jobs[name]["runs-on"] == "macos-latest"
        assert jobs[name]["continue-on-error"] is True
    assert jobs["package"]["needs"] == "test"
    # A Mac build is only made from code whose macOS tests passed.
    assert "needs.test-macos.result == 'success'" in jobs["package-macos"]["if"]


def test_a_release_needs_windows_and_linux_but_not_a_mac_build():
    release = yaml.safe_load(WORKFLOWS["ci.yml"])["jobs"]["release"]
    assert set(release["needs"]) == {"test", "package", "package-macos"}
    for needed in ("needs.test.result == 'success'", "needs.package.result == 'success'"):
        assert needed in release["if"]
    assert "package-macos.result" not in release["if"]
    assert release["environment"] == "release-signing"
    runs = "\n".join(step.get("run", "") for step in release["steps"])
    assert "artifacts/*-windows-setup.exe" in runs
    # The checksums are made from the files in hand, after the download and before signing.
    names = [step.get("name", step.get("uses", "")) for step in release["steps"]]
    assert names.index("Checksums") < names.index("Sign the checksums")
    assert "sha256sum * > SHA256SUMS" in runs
    assert "--draft" in runs
