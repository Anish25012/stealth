"""Guard the signing jobs and the packages they install."""

import re
import subprocess
import sys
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
    site = (ROOT / "site/index.html").read_text(encoding="utf-8")
    assert f"The current version is {__version__}." in site
    assert "macOS" not in notes.splitlines()[0]  # the release job adds that line with a build


ADVICE = (
    "Double-click to install. Don't run it as administrator. If it says access is denied, wait "
    "a minute and try again, as your antivirus may still be checking it."
)


@pytest.mark.parametrize(
    "page", ["site/index.html", "README.md", "docs/installing.md", "packaging/release-notes.md"]
)
def test_every_place_people_download_from_says_how_to_install(page):
    text = (ROOT / page).read_text(encoding="utf-8")
    plain = " ".join(re.sub(r"<[^>]+>|\*\*", "", text).split())
    assert ADVICE in plain


def test_the_installer_refuses_to_be_run_as_administrator_and_the_build_checks_it():
    """Installed that way, Stealth can't be removed without an administrator afterwards."""
    script = (ROOT / "packaging/installer.iss").read_text(encoding="utf-8")
    assert "PrivilegesRequired=lowest" in script
    guard = script[script.index("function InitializeSetup") :]
    guard = guard[: guard.index("\nend;")]
    assert "Result := (Kind <> ELEVATION_FULL)" in guard and "ELEVATION_FULL = 2;" in script
    assert "if not Result then" in guard and "SuppressibleMsgBox" in guard
    package = yaml.safe_load(WORKFLOWS["ci.yml"])["jobs"]["package"]
    run = next(s["run"] for s in package["steps"] if "smoke test, uninstall" in s.get("name", ""))
    refusal = run.index("/PRETENDRUNASADMIN=1")
    assert refusal < run.index("installer exited")  # before anything is installed
    assert "/PRETENDRUNASADMIN=1" in script
    for check in ("didn't refuse to install", "refused, but installed anyway"):
        assert refusal < run.index(check)


def test_macos_is_optional_and_the_required_jobs_never_run_on_it():
    jobs = yaml.safe_load(WORKFLOWS["ci.yml"])["jobs"]
    assert jobs["test"]["strategy"]["matrix"]["os"] == ["ubuntu-latest", "windows-latest"]
    assert jobs["package"]["strategy"]["matrix"]["include"] == [
        {"os": "windows-latest"},
        {"os": "ubuntu-latest"},
    ]
    for name in ("test", "package"):
        assert jobs[name]["runs-on"] == "${{ matrix.os }}"
        assert "if" not in jobs[name]
        assert not jobs[name].get("continue-on-error"), name
        assert all(not step.get("continue-on-error") for step in jobs[name]["steps"]), name
    assert jobs["package"]["needs"] == "test"
    for name in ("test-macos", "package-macos"):
        assert jobs[name]["runs-on"] == "macos-latest"
        assert jobs[name]["continue-on-error"] is True
        assert jobs[name]["timeout-minutes"] <= 60


def test_a_mac_build_is_only_made_and_released_after_every_macos_check_passed():
    jobs = yaml.safe_load(WORKFLOWS["ci.yml"])["jobs"]
    # continue-on-error hides a failed job's result from later jobs, so each job says it
    # finished through an output its very last step sets.
    for name, output in (("test-macos", "passed"), ("package-macos", "built")):
        job = jobs[name]
        last = job["steps"][-1]
        assert job["outputs"] == {output: f"${{{{ steps.{last['id']}.outputs.{output} }}}}"}
        assert last["run"] == f'echo "{output}=true" >> "$GITHUB_OUTPUT"'
        assert "if" not in last
        assert sum("GITHUB_OUTPUT" in step.get("run", "") for step in job["steps"]) == 1
    assert jobs["test-macos"]["steps"][-2]["run"].startswith("pytest")
    assert jobs["package-macos"]["steps"][-2]["uses"].startswith("actions/upload-artifact@")
    assert jobs["package-macos"]["needs"] == ["test", "test-macos"]
    assert jobs["package-macos"]["if"] == (
        "${{ !cancelled() && needs.test.result == 'success' "
        "&& needs.test-macos.outputs.passed == 'true' }}"
    )
    downloads = [
        step for step in jobs["release"]["steps"] if "download-artifact" in step.get("uses", "")
    ]
    assert [step["with"]["name"] for step in downloads] == [
        "stealth-Windows",
        "stealth-Linux",
        "stealth-macOS",
    ]
    assert [step.get("if") for step in downloads] == [
        None,
        None,
        "needs.package-macos.outputs.built == 'true'",
    ]
    assert all("pattern" not in step["with"] for step in downloads)


def test_a_release_needs_windows_and_linux_but_not_a_mac_build():
    release = yaml.safe_load(WORKFLOWS["ci.yml"])["jobs"]["release"]
    assert release["needs"] == ["test", "package", "upgrade", "package-macos"]
    assert release["if"] == (
        "${{ !cancelled() && startsWith(github.ref, 'refs/tags/v') "
        "&& needs.test.result == 'success' && needs.package.result == 'success' "
        "&& needs.upgrade.result == 'success' }}"
    )
    assert release["environment"] == "release-signing"
    names = [step.get("name") or step.get("uses", "").split("@")[0] for step in release["steps"]]
    assert names.index("Start with no build folders") < names.index("actions/download-artifact")
    order = [
        "actions/download-artifact",
        "Collect the installers",
        "Checksums",
        "Sign the checksums",
        "actions/attest-build-provenance",
        "Draft release",
    ]
    places = [max(i for i, name in enumerate(names) if name == wanted) for wanted in order]
    assert places == sorted(places)
    assert names.index("actions/download-artifact") < names.index("Collect the installers")
    runs = {step["name"]: step["run"] for step in release["steps"] if "name" in step}
    assert "sha256sum * > SHA256SUMS" in runs["Checksums"]
    assert "[ -e staging ] || [ -e artifacts ]" in runs["Start with no build folders"]
    assert "\nmkdir artifacts\n" in runs["Collect the installers"]
    draft = runs["Draft release"]
    assert "artifacts/* --draft --verify-tag" in draft
    assert '--notes-file "$RUNNER_TEMP/notes.md"' in draft
    assert draft.count("macOS") == 2  # one line for a build that's there, one warning if not


def collect(tmp_path, files, version="1.2.3"):
    """Run the release job's own "Collect the installers" script on made-up builds."""
    release = yaml.safe_load(WORKFLOWS["ci.yml"])["jobs"]["release"]
    script = next(s["run"] for s in release["steps"] if s.get("name") == "Collect the installers")
    code = script.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    for folder in ("windows", "linux", "macos"):
        (tmp_path / "staging" / folder).mkdir(parents=True)
    (tmp_path / "artifacts").mkdir()
    for name in files:
        (tmp_path / "staging" / name).write_bytes(b"x")
    done = subprocess.run(
        [sys.executable, "-", version], input=code, cwd=tmp_path, capture_output=True, text=True
    )
    return done, sorted(p.name for p in (tmp_path / "artifacts").iterdir())


WINDOWS = "windows/Stealth-1.2.3-windows-setup.exe"
LINUX = "linux/Stealth-1.2.3-linux-x86_64.tar.gz"
MAC = "macos/Stealth-1.2.3-macos-arm64.dmg"


def test_a_release_takes_exactly_this_versions_installers(tmp_path):
    done, files = collect(tmp_path, [WINDOWS, LINUX])
    assert done.returncode == 0, done.stderr
    assert files == ["Stealth-1.2.3-linux-x86_64.tar.gz", "Stealth-1.2.3-windows-setup.exe"]


def test_a_release_takes_the_mac_build_when_there_is_one(tmp_path):
    done, files = collect(tmp_path, [WINDOWS, LINUX, MAC])
    assert done.returncode == 0, done.stderr
    assert "Stealth-1.2.3-macos-arm64.dmg" in files
    assert len(files) == 3


@pytest.mark.parametrize(
    "files",
    [
        [LINUX],
        [WINDOWS],
        [WINDOWS, LINUX, "windows/extra.exe"],
        [WINDOWS, LINUX, "macos/Stealth-1.2.3-windows-setup.exe"],
        [WINDOWS, LINUX, "linux/Stealth-1.2.2-linux-x86_64.tar.gz"],
        ["windows/Stealth-1.2.2-windows-setup.exe", LINUX],
        [WINDOWS, LINUX, MAC, "macos/Stealth-1.2.3-macos-x86_64.dmg"],
    ],
)
def test_a_release_stops_on_a_missing_or_unexpected_file(tmp_path, files):
    done, _ = collect(tmp_path, files)
    assert done.returncode != 0


def test_a_release_waits_for_the_update_from_the_last_release_with_real_installers():
    jobs = yaml.safe_load(WORKFLOWS["ci.yml"])["jobs"]
    upgrade = jobs["upgrade"]
    assert upgrade["needs"] == "package" and upgrade["runs-on"] == "windows-latest"
    assert "if" not in upgrade  # every push and pull request, not only a release
    # The released installer is fetched by version and checked against a hash kept here.
    assert re.fullmatch(r"\d+\.\d+\.\d+", upgrade["env"]["FROM_VERSION"])
    assert re.fullmatch(r"[0-9a-f]{64}", upgrade["env"]["FROM_SHA256"])
    script = (ROOT / "packaging/upgrade_check/run.ps1").read_text(encoding="utf-8")
    assert "$env:FROM_SHA256" in script and "Get-FileHash" in script
    steps = upgrade["steps"]
    assert any(s.get("run") == "packaging/upgrade_check/run.ps1" for s in steps)
    assert any(
        s.get("uses", "").startswith("actions/download-artifact")
        and s["with"]["name"] == "stealth-Windows"
        for s in steps
    )
    kept = next(s for s in steps if s.get("uses", "").startswith("actions/upload-artifact"))
    assert kept["if"] == "always()" and kept["with"]["path"] == "upgrade-out"
