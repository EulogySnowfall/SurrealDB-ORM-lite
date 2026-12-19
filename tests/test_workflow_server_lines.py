"""Lint tests for the three supported SurrealDB server lines in the workflows (no database needed).

v0.50.0 adds SurrealDB 4.x, pinned in ``.surrealdb-version4x``, beside 2.x (``.surrealdb-version2x``) and 3.x
(``.surrealdb-version``). Every workflow that starts a server must start each line, and the 4.x line needs its own
daily monitor — otherwise its patches go unnoticed the way 3.2.1 to 3.2.4 did before the 3.x monitor existed.

Text, not a YAML parse, to match ``test_workflow_health_probe.py``. Where a check is about shell behaviour (the
versioned store chosen per line, the monitor's matrix rewrite), the shell itself is run on the extracted lines.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"

#: Pin file of each line, oldest line first (the order of the CI matrix).
PIN_FILES = {"2": ".surrealdb-version2x", "3": ".surrealdb-version", "4": ".surrealdb-version4x"}

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash to run the workflow shell")


def _text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def _pin(line: str) -> str:
    return (ROOT / PIN_FILES[line]).read_text(encoding="utf-8").strip()


def _job(workflow: str, job: str) -> str:
    """The block of *job* in *workflow*: from its key to the next top-level job."""
    text = _text(workflow)
    match = re.search(rf"^  {re.escape(job)}:$", text, re.MULTILINE)
    assert match, f"job {job} is gone from {workflow} — update this test"
    block = text[match.end() :]
    following = re.search(r"^  [a-z][a-z0-9-]*:$", block, re.MULTILINE)
    return block[: following.start()] if following else block


class TestCiMatrix:
    def test_the_matrix_holds_the_three_pins_oldest_first(self) -> None:
        expected = ", ".join(f"'v{_pin(line)}'" for line in ("2", "3", "4"))
        assert f"surrealdb-version: [{expected}]" in _text("ci.yml")


class TestVersionedServer:
    """``tests/test_time_travel.py`` reads history from a second server started with versioned storage."""

    @staticmethod
    def _store_for(tag: str) -> subprocess.CompletedProcess[str]:
        text = _text("ci.yml")
        start = text.index('case "${{ matrix.surrealdb-version }}" in')
        end = text.index("esac", start) + len("esac")
        script = text[start:end].replace("${{ matrix.surrealdb-version }}", "$1")
        return subprocess.run(
            ["bash", "-c", f'set -e\n{script}\necho "$store"', "_", tag],
            capture_output=True,
            text=True,
            timeout=30,
        )

    @needs_bash
    @pytest.mark.parametrize(
        ("line", "store"),
        [
            ("2", "surrealkv+versioned:///data/db"),
            ("3", "surrealkv:///data/db?versioned=true"),
            ("4", "surrealkv:///data/db?versioned=true"),
        ],
    )
    def test_each_line_gets_its_versioned_store(self, line: str, store: str) -> None:
        result = self._store_for(f"v{_pin(line)}")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == store

    @needs_bash
    def test_an_unknown_line_fails_instead_of_guessing_a_store(self) -> None:
        """A fifth line must be added on purpose: a store URL that line does not understand fails late and obscurely."""
        result = self._store_for("v5.0.0")
        assert result.returncode != 0
        assert "v5.0.0" in result.stderr


class TestMixedLinesJob:
    def test_it_starts_the_three_pinned_lines(self) -> None:
        block = _job("ci.yml", "mixed-lines")
        for pin_file in PIN_FILES.values():
            assert f"$(cat {pin_file})" in block, f"mixed-lines does not start the {pin_file} line"

    def test_it_names_each_line_by_its_port(self) -> None:
        block = _job("ci.yml", "mixed-lines")
        ports = {line: re.search(rf"SURREALDB_PORT_{line}X: (\d+)", block) for line in PIN_FILES}
        assert all(ports.values()), ports
        values = {line: match.group(1) for line, match in ports.items() if match}
        assert len(set(values.values())) == 3, values
        for line, port in values.items():
            assert re.search(
                rf"-p {port}:8000 \\\n\s*\"surrealdb/surrealdb:v\$\(cat {re.escape(PIN_FILES[line])}\)\"", block
            ), f"SURREALDB_PORT_{line}X={port} is not the port the {line}.x server is published on"


class TestDependabotAutomerge:
    def test_it_runs_on_pull_request(self) -> None:
        """Issue #480: GitHub blocks ``pull_request_target`` on public repositories by default.

        Every run of the workflow ended in ``startup_failure`` from 2026-12-03, so no Dependabot pull request was
        merged or versioned. It runs on ``pull_request``, which also runs Dependabot's branch as Dependabot sent it.
        """
        text = _text("dependabot-automerge.yml")
        trigger = text.split("\non:\n", 1)[1].split("\n\n", 1)[0]
        assert re.search(r"^  pull_request:\n    types: \[opened, synchronize, reopened\]$", trigger, re.MULTILINE), trigger
        assert "pull_request_target" not in trigger, trigger

    def test_it_acts_on_dependabot_pull_requests_only(self) -> None:
        """The pull request's author and the event's actor are both Dependabot, read from the environment."""
        block = _job("dependabot-automerge.yml", "check-dependabot")
        assert "PR_AUTHOR: ${{ github.event.pull_request.user.login }}" in block, block
        assert "ACTOR: ${{ github.actor }}" in block, block
        assert '[[ "$PR_AUTHOR" == "dependabot[bot]" && "$ACTOR" == "dependabot[bot]" ]]' in block, block
        assert '${{ github.actor }}" ==' not in block, "the actor must not be expanded into the shell"

    RELEASE = "${{ secrets.PAT_TOKEN }}"

    @staticmethod
    def _guard() -> str:
        """The shell of the step that stops the ``automerge`` job when the release identity is not configured."""
        block = _job("dependabot-automerge.yml", "automerge")
        step = block.split("- name: Require the release identity\n", 1)
        assert len(step) == 2, "the automerge job lost its release identity guard"
        script = step[1].split("run: |\n", 1)[1]
        lines = []
        for line in script.splitlines():
            if line.strip() and not line.startswith(" " * 10):
                break
            lines.append(line[10:])
        return "\n".join(lines)

    @staticmethod
    def _step(block: str, name: str) -> str:
        """The step called *name* in a job *block*, up to the next step."""
        parts = block.split(f"      - name: {name}\n", 1)
        assert len(parts) == 2, f"step {name!r} is gone — update this test"
        return re.split(r"^      - name: ", parts[1], maxsplit=1, flags=re.MULTILINE)[0]

    def test_the_release_steps_have_no_silent_fallback(self) -> None:
        """Issue #480: the version bump PR must start CI, or its strict ``CI Success`` check never reports.

        Pushed and opened by the workflow's default identity, the branch starts no workflow at all, so the PR's
        auto-merge waits forever and nothing is tagged or published while every job stays green. The release steps
        use the release identity only, and the guard below makes its absence a visible failure.
        """
        block = _job("dependabot-automerge.yml", "automerge")
        assert "github.token" not in block, "a fallback would let the version bump PR wait silently forever"
        opening = self._step(block, "Open version bump PR")
        assert f"GH_TOKEN: {self.RELEASE}" in opening, opening
        assert 'git push "https://x-access-token:${GH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"' in opening, opening
        assert "gh pr create" in opening, opening

    def test_the_workflow_is_read_only_outside_the_automerge_job(self) -> None:
        """The test job installs and runs the updated dependencies: it gets a read-only workflow identity."""
        text = _text("dependabot-automerge.yml")
        top = text.split("\npermissions:\n", 1)[1].split("\n\n", 1)[0]
        assert top.strip() == "contents: read", top
        block = _job("dependabot-automerge.yml", "automerge")
        granted = block.split("    permissions:\n", 1)
        assert len(granted) == 2, "the automerge job lost its own permissions"
        assert granted[1].split("\n\n", 1)[0].split("\n    steps:", 1)[0].split() == [
            "contents:",
            "write",
            "pull-requests:",
            "write",
        ], granted[1]
        for job in ("check-dependabot", "test-dependabot"):
            assert "permissions:" not in _job("dependabot-automerge.yml", job), job

    @pytest.mark.parametrize("job", ["test-dependabot", "automerge"])
    def test_no_checkout_keeps_credentials(self, job: str) -> None:
        """Neither checkout leaves a credential in ``.git/config`` for the code that runs after it."""
        block = _job("dependabot-automerge.yml", job)
        checkouts = block.split("uses: actions/checkout@")[1:]
        assert checkouts, f"{job} has no checkout"
        for checkout in checkouts:
            options = checkout.split("      - name:", 1)[0]
            assert "persist-credentials: false" in options, options
            assert "token:" not in options, options

    def test_the_lockfile_is_built_without_the_release_identity(self) -> None:
        """``uv lock`` may build an sdist of an updated dependency: no release identity in its environment."""
        block = _job("dependabot-automerge.yml", "automerge")
        preparing = self._step(block, "Prepare version bump")
        assert "uv lock" in preparing, preparing
        assert "secrets." not in preparing, preparing
        assert "git push" not in preparing, preparing
        assert block.index("- name: Prepare version bump") < block.index("- name: Open version bump PR")

    def test_the_guard_runs_first(self) -> None:
        """The guard stops the job before the Dependabot pull request is merged, so it stays open and visible."""
        block = _job("dependabot-automerge.yml", "automerge")
        steps = re.findall(r"^      - name: (.+)$", block, re.MULTILINE)
        assert steps[0] == "Require the release identity", steps
        assert f"RELEASE_IDENTITY: {self.RELEASE}" in block.split("- name: Checkout code", 1)[0]

    @needs_bash
    @pytest.mark.parametrize(("value", "code"), [("", 1), ("configured", 0)])
    def test_the_guard_fails_when_the_release_identity_is_missing(self, value: str, code: int) -> None:
        result = subprocess.run(
            ["bash", "-c", self._guard()],
            env={"RELEASE_IDENTITY": value, "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == code, result
        if code:
            assert result.stdout.startswith("::error title="), result.stdout
            assert "#480" in result.stdout, result.stdout

    def test_it_tests_the_three_pinned_lines(self) -> None:
        block = _job("dependabot-automerge.yml", "test-dependabot")
        for line, pin_file in PIN_FILES.items():
            start = re.search(
                rf"start_one surrealdb-{line}x \"\$\(tr -d '\[:space:\]' < {re.escape(pin_file)}\)\"\s+(\d+)", block
            )
            assert start, f"test-dependabot does not start the {line}.x line"
            port = start.group(1)
            assert re.search(rf"SURREALDB_PORT: {port}\n\s*run: (\|\s*)?uv run pytest tests/", block), (
                f"test-dependabot starts the {line}.x line on :{port} but runs no suite against it"
            )
            assert f"surrealdb-{line}x" in block.split("docker rm -f", 1)[1].splitlines()[0]


class TestFourXMonitor:
    CALLER = "surrealdb-4x-monitor.yml"

    def test_it_calls_the_reusable_monitor_for_line_4(self) -> None:
        text = _text(self.CALLER)
        assert "uses: ./.github/workflows/surrealdb-monitor.yml" in text
        assert "line: '4'" in text
        assert "pin-file: .surrealdb-version4x" in text
        assert "version-source: dockerhub" in text

    def test_it_runs_daily_apart_from_the_other_monitors(self) -> None:
        crons = {
            name: re.findall(r"cron: '([^']+)'", _text(name))
            for name in (self.CALLER, "surrealdb-security.yml", "surrealdb-3x-monitor.yml")
        }
        assert all(len(found) == 1 for found in crons.values()), crons
        assert len({found[0] for found in crons.values()}) == 3, crons
        assert crons[self.CALLER][0].endswith(" * * *"), crons[self.CALLER]

    def test_the_reusable_monitor_documents_line_4(self) -> None:
        assert '"4"' in _text("surrealdb-monitor.yml").split("line:", 1)[1].split("type:", 1)[0]

    @needs_bash
    def test_the_matrix_rewrite_touches_only_the_4x_entry(self, tmp_path: Path) -> None:
        """The monitor's ``sed`` on a copy of the real ``ci.yml``: a 4.x bump leaves the 2.x and 3.x entries alone."""
        (command,) = [
            line.strip()
            for line in _text("surrealdb-monitor.yml").splitlines()
            if line.strip().startswith("sed -i -E \"s/'v${LINE}")
        ]
        copy = tmp_path / ".github" / "workflows" / "ci.yml"
        copy.parent.mkdir(parents=True)
        copy.write_text(_text("ci.yml"), encoding="utf-8")
        result = subprocess.run(
            ["bash", "-c", command],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=tmp_path,
            env={"LINE": "4", "DOCKER_TAG": "v4.9.9", "PATH": "/usr/bin:/bin"},
        )
        assert result.returncode == 0, result.stderr
        expected = f"surrealdb-version: ['v{_pin('2')}', 'v{_pin('3')}', 'v4.9.9']"
        assert expected in copy.read_text(encoding="utf-8")
