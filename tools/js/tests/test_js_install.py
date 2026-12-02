# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""The one Node step a conformance.yaml cannot name portably."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import otel_conformance_js
from otel_conformance_js import (
    BUILD_MARKER,
    LayoutError,
    build_root,
    npm_command,
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / BUILD_MARKER).write_text("", encoding="utf-8")
    return tmp_path


class TestFindingTheBuild:
    def test_it_is_found_from_a_scenario_directory(self, root: Path) -> None:
        """How deep a scenario sits is the layout's business, not its own."""
        scenario = root / "express" / "opentelemetry-express" / "server"
        scenario.mkdir(parents=True)

        assert build_root(scenario) == root

    def test_the_build_root_itself_counts(self, root: Path) -> None:
        assert build_root(root) == root

    def test_being_outside_a_build_says_so(self, tmp_path: Path) -> None:
        with pytest.raises(LayoutError, match=BUILD_MARKER):
            build_root(tmp_path)


class TestInstalling:
    def test_missing_build_root_is_reported(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        message = "no Node conformance build here"

        def fail_to_find_build() -> Path:
            raise LayoutError(message)

        monkeypatch.setattr(
            otel_conformance_js, "build_root", fail_to_find_build
        )

        assert otel_conformance_js.main(["install"]) == 1
        assert capsys.readouterr().err == f"{message}\n"

    def test_it_installs_from_the_committed_lockfile(self) -> None:
        """`ci`, not `install`: a run measures the pinned versions."""
        assert npm_command()[-1] == "ci"

    def test_npm_is_found_the_way_a_shell_would_find_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """On Windows npm is a `.cmd`, which a direct spawn would not find."""
        monkeypatch.setattr(
            otel_conformance_js.shutil,
            "which",
            lambda name: f"C:/node/{name}.cmd",
        )

        assert npm_command()[0] == "C:/node/npm.cmd"

    def test_it_installs_the_whole_build_rather_than_one_scenario(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[tuple[list[str], Path]] = []
        monkeypatch.setattr(otel_conformance_js, "build_root", lambda: root)
        monkeypatch.setattr(
            otel_conformance_js.subprocess,
            "call",
            lambda command, cwd, creationflags: (
                calls.append((command, cwd)) or 0
            ),
        )

        assert otel_conformance_js.main(["install"]) == 0
        assert calls[0][1] == root


COORDINATE = "@scope/instrumentation"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "scenarios" / "browser"
    target.mkdir(parents=True)
    (target / "conformance.yaml").write_text(
        """instrumented_library: chrome
instrumentation_library: browser
artifacts:
  - role: instrumentation_library
    ecosystem: npm
    coordinate: "@scope/instrumentation"
scenarios:
  logs:
    run: node logs.js
""",
        encoding="utf-8",
    )
    manifest = {
        "name": "consumer",
        "version": "9.9.9",
        "dependencies": {COORDINATE: "^1.0.0"},
    }
    (target / "package.json").write_text(json.dumps(manifest))
    lock = {"lockfileVersion": 3, "packages": {"scenarios/browser": manifest}}
    (tmp_path / BUILD_MARKER).write_text(json.dumps(lock))
    monkeypatch.chdir(target)
    monkeypatch.delenv("OTEL_CONFORMANCE_ARTIFACTS_FILE", raising=False)
    monkeypatch.setattr(
        otel_conformance_js.subprocess, "call", lambda *a, **kw: 0
    )
    return target


def install_copy(root: Path, directory: Path, version: str) -> Path:
    package = directory / "node_modules" / COORDINATE
    package.mkdir(parents=True)
    manifest = package / "package.json"
    manifest.write_text(
        json.dumps({"name": COORDINATE, "version": version}), encoding="utf-8"
    )
    lockfile = root / BUILD_MARKER
    lock = json.loads(lockfile.read_text(encoding="utf-8"))
    lock["packages"][package.relative_to(root).as_posix()] = {
        "version": version
    }
    lockfile.write_text(json.dumps(lock), encoding="utf-8")
    return manifest


def test_install_records_the_copy_resolved_from_the_workspace(
    tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_copy(tmp_path, tmp_path, "2.0.0")
    install_copy(tmp_path, workspace, "1.2.0-beta.2")
    output = tmp_path / "staging" / "result.json"
    monkeypatch.setenv("OTEL_CONFORMANCE_ARTIFACTS_FILE", str(output))

    assert otel_conformance_js.main(["install"]) == 0

    document = json.loads(output.read_text(encoding="utf-8"))
    assert document["generated_by"] == "otel-conformance-js install"
    assert document["artifacts"] == [
        {
            "role": "instrumentation_library",
            "ecosystem": "npm",
            "coordinate": COORDINATE,
            "version": "1.2.0-beta.2",
        }
    ]
    assert not (workspace / "output" / "artifacts.json").exists()


def test_standalone_install_stages_hoisted_version_in_output(
    tmp_path: Path, workspace: Path
) -> None:
    install_copy(tmp_path, tmp_path, "1.7.0")
    committed = workspace / "artifacts.json"
    committed.write_text("old snapshot", encoding="utf-8")

    assert otel_conformance_js.main(["install"]) == 0

    staged = workspace / "output" / "artifacts.json"
    assert json.loads(staged.read_text())["artifacts"][0]["version"] == "1.7.0"
    assert committed.read_text() == "old snapshot"


def test_target_below_workspace_uses_the_importing_packages_dependencies(
    tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = workspace / "client"
    target.mkdir()
    (workspace / "conformance.yaml").rename(target / "conformance.yaml")
    install_copy(tmp_path, workspace, "1.2.3")
    install_copy(tmp_path, target, "2.0.0")
    monkeypatch.chdir(target)

    assert otel_conformance_js.main(["install"]) == 0
    staged = target / "output" / "artifacts.json"
    assert (
        json.loads(staged.read_bytes())["artifacts"][0]["version"] == "1.2.3"
    )


@pytest.mark.parametrize("installed", [None, "1.2.4", "^1.2.3"])
def test_missing_or_inconsistent_install_fails_without_replacing_output(
    tmp_path: Path,
    workspace: Path,
    installed: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    install_copy(tmp_path, tmp_path, "1.0.0")
    manifest = install_copy(tmp_path, workspace, "1.2.3")
    if installed is None:
        manifest.unlink()
    else:
        manifest.write_text(
            json.dumps({"name": COORDINATE, "version": installed})
        )
    output = workspace / "output" / "artifacts.json"
    output.parent.mkdir()
    output.write_text("previous snapshot")

    assert otel_conformance_js.main(["install"]) != 0
    assert COORDINATE in capsys.readouterr().err
    assert output.read_text() == "previous snapshot"


def test_linked_workspace_uses_its_locked_target_version(
    tmp_path: Path, workspace: Path
) -> None:
    source = tmp_path / "packages" / "instrumentation"
    source.mkdir(parents=True)
    manifest = {"name": COORDINATE, "version": "1.2.3"}
    (source / "package.json").write_text(json.dumps(manifest))
    link = tmp_path / "node_modules" / COORDINATE
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(source, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")
    lockfile = tmp_path / BUILD_MARKER
    lock = json.loads(lockfile.read_text())
    lock["packages"]["packages/instrumentation"] = manifest
    lock["packages"][f"node_modules/{COORDINATE}"] = {
        "link": True,
        "resolved": "packages/instrumentation",
    }
    lockfile.write_text(json.dumps(lock))

    assert otel_conformance_js.main(["install"]) == 0
    output = workspace / "output" / "artifacts.json"
    assert json.loads(output.read_text())["artifacts"][0]["version"] == "1.2.3"


def test_workspace_range_and_unrelated_workspace_copy_do_not_resolve(
    tmp_path: Path, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    install_copy(tmp_path, workspace.parent / "other", "1.9.0")

    assert otel_conformance_js.main(["install"]) != 0
    assert COORDINATE in capsys.readouterr().err
    assert not (workspace / "output" / "artifacts.json").exists()


def test_failed_npm_ci_never_produces_artifacts(
    tmp_path: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_copy(tmp_path, tmp_path, "1.2.0")
    monkeypatch.setattr(
        otel_conformance_js.subprocess, "call", lambda *a, **kw: 7
    )

    assert otel_conformance_js.main(["install"]) == 7
    assert not (workspace / "output" / "artifacts.json").exists()
