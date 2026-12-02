# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""The session around a run: commands, ``setup``, and the data file.

A command the package got wrong is a failed scenario, not an exception, so
one bad ``run:`` entry doesn't take the whole run down with it. Running a
scenario needs weaver, so the tests that don't exercise it drive the session
directly.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest

from opentelemetry.conformance import (
    AttributeMatcher,
    InstrumentationScopeExpectation,
    SpanExpectation,
    SpanMatch,
    SpecError,
    WeaverSpec,
    _session,
    conformance_session,
    load_spec,
)
from opentelemetry.conformance._artifacts import ARTIFACTS_ENV, ARTIFACTS_FILE
from opentelemetry.conformance._session import (
    ConformanceSession,
    _run_command,
    _start_weaver,
)

SPEC = """
instrumented_library: demo
instrumentation_library: demo-instrumentation
scenarios:
  inference:
    run: python inference.py
  tool_calling:
    run: python tool_calling.py
"""


def test_a_command_that_runs(tmp_path: Path) -> None:
    completed = _run_command(
        (sys.executable, "-c", "print('hello')"), cwd=tmp_path, env={}
    )

    assert completed.returncode == 0
    assert completed.stdout.strip() == "hello"


def test_a_command_that_does_not_exist(tmp_path: Path) -> None:
    completed = _run_command(
        ("definitely-not-a-command", "--flag"), cwd=tmp_path, env={}
    )

    assert completed.returncode == 1
    assert "definitely-not-a-command --flag" in completed.stderr


def test_a_command_that_overruns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_CONFORMANCE_SCENARIO_TIMEOUT", "0.5")

    completed = _run_command(
        (sys.executable, "-c", "import time; time.sleep(30)"),
        cwd=tmp_path,
        env={},
    )

    assert completed.returncode == 1
    assert "did not finish within" in completed.stderr


def test_weaver_starts_one_process() -> None:
    attempts: list[_FakeWeaver] = []

    def factory() -> _FakeWeaver:
        weaver = _FakeWeaver(fail_start=False)
        attempts.append(weaver)
        return weaver

    with _start_weaver(factory) as weaver:
        assert weaver is attempts[0]

    assert len(attempts) == 1
    assert attempts[0].starts == 1
    assert attempts[0].closes == 1


def test_weaver_startup_timeout_closes_without_retrying() -> None:
    attempts: list[_FakeWeaver] = []

    def factory() -> _FakeWeaver:
        weaver = _FakeWeaver(fail_start=True)
        attempts.append(weaver)
        return weaver

    with pytest.raises(TimeoutError), _start_weaver(factory):
        pass

    assert len(attempts) == 1
    assert attempts[0].starts == 1
    assert attempts[0].closes == 1


def test_weaver_closes_when_the_scenario_raises() -> None:
    weaver = _FakeWeaver(fail_start=False)

    with pytest.raises(RuntimeError, match="scenario failed"):
        with _start_weaver(lambda: weaver):
            raise RuntimeError("scenario failed")

    assert weaver.starts == 1
    assert weaver.closes == 1


class _FakeWeaver:
    def __init__(self, *, fail_start: bool) -> None:
        self.fail_start = fail_start
        self.starts = 0
        self.closes = 0

    def start(self) -> _FakeWeaver:
        self.starts += 1
        if self.fail_start:
            raise TimeoutError
        return self

    def close(self) -> None:
        self.closes += 1


def test_the_scenario_gets_exactly_the_environment_it_was_given(
    tmp_path: Path,
) -> None:
    completed = _run_command(
        (sys.executable, "-c", "import os; print(os.environ['DECLARED'])"),
        cwd=tmp_path,
        env={"DECLARED": "value"},
    )

    assert completed.returncode == 0
    assert completed.stdout.strip() == "value"


def test_scope_expectation_is_rendered_beside_declared_policies(
    directory: Path, tmp_path: Path
) -> None:
    policies = directory / "policies"
    policies.mkdir()
    (policies / "declared.rego").write_text("package live_check_advice\n")
    opened = session(directory, tmp_path / "data.json")
    scenario = replace(
        opened.spec.scenarios["inference"],
        spans=(
            SpanExpectation(
                match=SpanMatch(
                    attributes={"operation": "chat"},
                    kind="SPAN_KIND_CLIENT",
                ),
                instrumentation_scope=InstrumentationScopeExpectation(
                    schema_url=AttributeMatcher(present=True)
                ),
            ),
        ),
    )

    with opened._scenario_policies(
        scenario, WeaverSpec(policies="policies")
    ) as rendered:
        assert rendered is not None
        rendered_path = Path(rendered)
        assert (rendered_path / "declared.rego").is_file()
        scope_policy = (
            rendered_path / "instrumentation_scope_validation.rego"
        ).read_text()
        assert (
            '"global": {"name": {"present": true}, '
            '"schema_url": {"present": true}}' in scope_policy
        )
        assert '"schema_url": {"present": true}' in scope_policy
        assert '"operation": "chat"' in scope_policy
        assert '"kind": "client"' in scope_policy


def test_generated_scope_policy_does_not_replace_a_declared_policy(
    directory: Path, tmp_path: Path
) -> None:
    policies = directory / "policies"
    policies.mkdir()
    (policies / "instrumentation_scope_validation.rego").write_text(
        "package live_check_advice\n"
    )
    opened = session(directory, tmp_path / "data.json")
    scenario = opened.spec.scenarios["inference"]

    with pytest.raises(SpecError, match="conflicts with generated policy"):
        with opened._scenario_policies(
            scenario, WeaverSpec(policies="policies")
        ):
            pass


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    (tmp_path / "conformance.yaml").write_text(SPEC)
    return tmp_path


def session(
    directory: Path,
    data_file: Path,
    setup: tuple[str, ...] | None = None,
    report_dir: Path | None = None,
    otlp_protocol: Literal["grpc", "http/protobuf"] = "grpc",
) -> ConformanceSession:
    return ConformanceSession(
        replace(
            load_spec(directory),
            setup=setup,
            otlp_protocol=otlp_protocol,
        ),
        report_dir if report_dir is not None else directory / "reports",
        variables={"ROOT": str(directory)},
        weaver=WeaverSpec(registry="model"),
        env={},
        data_file=data_file,
        build_data=lambda reports, spec: {
            "library": spec.instrumented_library,
            "reports": reports.name,
        },
    )


def test_weaver_reserves_distinct_ports(
    directory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("opentelemetry.test.weaver_live_check")

    ports: list[int] = []

    def construct(
        *, otlp_port: int, admin_port: int, **kwargs: object
    ) -> None:
        ports.extend([otlp_port, admin_port])
        assert 0 < otlp_port <= 65535
        assert 0 < admin_port <= 65535
        assert otlp_port != admin_port
        for port in ports:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as other:
                with pytest.raises(OSError):
                    other.bind(("127.0.0.1", port))
        raise RuntimeError("weaver configured")

    monkeypatch.setattr(
        "opentelemetry.conformance._weaver.WeaverLiveCheck", construct
    )

    with pytest.raises(RuntimeError, match="weaver configured"):
        session(directory, tmp_path / "data.json").run("inference")

    assert len(ports) == 2
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as other:
            other.bind(("127.0.0.1", port))


@pytest.mark.parametrize("index", [None, 3])
@pytest.mark.parametrize(
    ("otlp_protocol", "otlp_endpoint"),
    [
        ("grpc", "http://localhost:4317"),
        ("http/protobuf", "http://127.0.0.1:12345"),
    ],
)
def test_scenario_uses_only_generic_otlp_configuration(
    directory: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    otlp_protocol: Literal["grpc", "http/protobuf"],
    otlp_endpoint: str,
    index: int | None,
) -> None:
    captured: dict[str, str] = {}

    def run(
        command: tuple[str, ...],
        *,
        cwd: Path,
        env: dict[str, str],
    ) -> subprocess.CompletedProcess[str]:
        captured.update(env)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(_session, "_run_command", run)
    for signal in ("TRACES", "METRICS", "LOGS"):
        monkeypatch.setenv(
            f"OTEL_EXPORTER_OTLP_{signal}_ENDPOINT",
            "http://example.com:4317",
        )
        monkeypatch.setenv(
            f"OTEL_EXPORTER_OTLP_{signal}_PROTOCOL",
            "ambient",
        )
    opened = session(
        directory,
        tmp_path / "data.json",
        otlp_protocol=otlp_protocol,
    )

    opened._execute(  # noqa: SLF001
        replace(opened.spec.scenarios["inference"], index=index),
        otlp_endpoint,
    )

    assert captured["OTEL_EXPORTER_OTLP_ENDPOINT"] == otlp_endpoint
    assert captured["OTEL_EXPORTER_OTLP_PROTOCOL"] == otlp_protocol
    if index is not None:
        assert captured["OTEL_CONFORMANCE_SCENARIO_INDEX"] == str(index)
    for signal in ("TRACES", "METRICS", "LOGS"):
        assert f"OTEL_EXPORTER_OTLP_{signal}_ENDPOINT" not in captured
        assert f"OTEL_EXPORTER_OTLP_{signal}_PROTOCOL" not in captured


def test_a_complete_run_writes_the_data_file(
    directory: Path, tmp_path: Path
) -> None:
    data_file = tmp_path / "nested" / "data.json"
    opened = session(directory, data_file)
    opened._ran.update(["inference", "tool_calling"])

    opened.close()

    assert json.loads(data_file.read_text()) == {
        "library": "demo",
        "reports": "reports",
    }


def test_a_filtered_run_leaves_the_data_file_alone(
    directory: Path, tmp_path: Path
) -> None:
    """A reduction over the reports only holds across a whole run."""
    data_file = tmp_path / "data.json"
    opened = session(directory, data_file)
    opened._ran.add("inference")

    opened.close()

    assert not data_file.exists()


def test_a_run_that_raised_leaves_the_data_file_alone(
    directory: Path, tmp_path: Path
) -> None:
    """Its reports cover part of a run; reducing them would commit a half-run."""
    data_file = tmp_path / "data.json"

    with pytest.raises(RuntimeError, match="harness"):
        with session(directory, data_file) as opened:
            opened._ran.update(["inference", "tool_calling"])
            raise RuntimeError("the harness broke")

    assert not data_file.exists()


def test_a_run_whose_scenarios_failed_still_writes_the_data_file(
    directory: Path, tmp_path: Path
) -> None:
    """A violation is the result, not an error — the run still reduces."""
    data_file = tmp_path / "data.json"

    with session(directory, data_file) as opened:
        opened._ran.update(["inference", "tool_calling"])

    assert json.loads(data_file.read_text()) == {
        "library": "demo",
        "reports": "reports",
    }


def test_setup_is_optional(directory: Path, tmp_path: Path) -> None:
    assert session(directory, tmp_path / "data.json").setup() is None


def test_setup_runs_the_declared_command(
    directory: Path, tmp_path: Path
) -> None:
    completed = session(
        directory,
        tmp_path / "data.json",
        setup=(sys.executable, "-c", "print('prepared')"),
    ).setup()

    assert completed is not None
    assert completed.stdout.strip() == "prepared"


def test_a_failing_setup_stops_the_session(
    directory: Path, tmp_path: Path
) -> None:
    opened = session(
        directory,
        tmp_path / "data.json",
        setup=(sys.executable, "-c", "raise SystemExit(3)"),
    )

    with pytest.raises(RuntimeError, match="setup command"):
        opened.setup()


@pytest.fixture
def selected(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (directory / "conformance.yaml").write_text(
        SPEC
        + """
setup: install
artifacts:
  - role: instrumented_library
    ecosystem: npm
    coordinate: demo
"""
    )
    monkeypatch.setattr(_session, "check_weaver", lambda: None)
    return directory


def manifest(version: str, coordinate: str = "demo") -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "generated_by": "demo-setup",
            "artifacts": [
                {
                    "role": "instrumented_library",
                    "ecosystem": "npm",
                    "coordinate": coordinate,
                    "version": version,
                }
            ],
        }
    )


@pytest.fixture
def installs(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    paths: list[Path] = []

    def install(
        command: tuple[str, ...], *, cwd: Path, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        stage = Path(env[ARTIFACTS_ENV])
        paths.append(stage)
        stage.write_text(manifest(f"1.0.{len(paths)}"))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(_session, "_run_command", install)
    return paths


def test_repeated_setup_binds_only_the_last_install_to_a_complete_run(
    selected: Path, installs: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = selected / "data.json"
    sidecar = selected / ARTIFACTS_FILE
    data.write_text("old coverage")
    sidecar.write_text(manifest("0.9.0"))
    monkeypatch.setenv(ARTIFACTS_ENV, str(sidecar))
    with conformance_session(
        selected,
        weaver=WeaverSpec(registry="model"),
        build_data=lambda *_: {"run": "new"},
    ) as opened:
        opened._ran.add("inference")
        opened.setup()
        opened._ran.add("tool_calling")
        assert not opened._ran.issuperset(opened.spec.scenarios)
        assert sidecar.read_text() == manifest("0.9.0")
        opened._ran.add("inference")

    assert len(set(installs)) == 2
    assert all(not stage.exists() for stage in installs)
    assert json.loads(data.read_text()) == {"run": "new"}
    assert sidecar.read_text() == manifest("1.0.2")


@pytest.mark.parametrize(
    "outcome",
    ["setup-only", "filtered", "abort", "reduce-error", "custom", "sidecar"],
)
def test_only_canonical_completed_reductions_change_provenance(
    selected: Path, installs: list[Path], outcome: str
) -> None:
    def reduce(*_: object) -> str:
        if outcome == "reduce-error":
            raise RuntimeError(outcome)
        return "new coverage"

    data = selected / "data.json"
    sidecar = selected / ARTIFACTS_FILE
    data.write_text("old coverage")
    sidecar.write_text(manifest("1.0.0"))
    destination = None
    if outcome == "custom":
        destination = selected / "other.json"
        destination.hardlink_to(data)
    elif outcome == "sidecar":
        destination = sidecar

    def run() -> None:
        with conformance_session(
            selected,
            data_file=destination,
            weaver=WeaverSpec(registry="model"),
            build_data=reduce,
        ) as opened:
            if outcome == "filtered":
                opened._ran.add("inference")
            elif outcome != "setup-only":
                opened._ran.update(opened.spec.scenarios)
            if outcome == "abort":
                raise RuntimeError(outcome)

    if outcome in {"abort", "reduce-error"}:
        with pytest.raises(RuntimeError, match=outcome):
            run()
    elif outcome == "sidecar":
        with pytest.raises(SpecError, match="overwrite selected artifacts"):
            run()
    else:
        run()
    assert len(installs) == 1
    assert data.read_text() == "old coverage"
    assert sidecar.read_text() == manifest("1.0.0")
    if outcome == "custom":
        assert (
            json.loads((selected / "other.json").read_text()) == "new coverage"
        )


@pytest.mark.parametrize("contents", [None, "{}", manifest("1.0.0", "other")])
def test_a_selected_setup_must_supply_the_declared_artifacts(
    selected: Path, monkeypatch: pytest.MonkeyPatch, contents: str | None
) -> None:
    def install(
        command: tuple[str, ...], *, cwd: Path, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        if contents is not None:
            Path(env[ARTIFACTS_ENV]).write_text(contents)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(_session, "_run_command", install)
    (selected / ARTIFACTS_FILE).write_text(manifest("0.9.0"))
    with pytest.raises(SpecError, match="setup artifacts"):
        with conformance_session(
            selected, weaver=WeaverSpec(registry="model")
        ):
            pytest.fail("setup did not validate the installed versions")
    assert (selected / ARTIFACTS_FILE).read_text() == manifest("0.9.0")


def test_interrupted_publication_never_labels_new_data_with_old_versions(
    selected: Path, installs: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    sidecar = selected / ARTIFACTS_FILE
    original = Path.replace

    def replace_file(source: Path, destination: Path) -> Path:
        if destination == sidecar:
            raise OSError("interrupted sidecar publication")
        return original(source, destination)

    monkeypatch.setattr(Path, "replace", replace_file)
    sidecar.write_text(manifest("1.0.0"))
    with pytest.raises(OSError, match="interrupted sidecar"):
        with conformance_session(
            selected,
            weaver=WeaverSpec(registry="model"),
            build_data=lambda *_: "new",
        ) as opened:
            opened._ran.update(opened.spec.scenarios)
    assert json.loads((selected / "data.json").read_text()) == "new"
    assert not sidecar.exists()
    assert len(installs) == 1


def test_overlapping_runs_cannot_mix_one_targets_reports(
    selected: Path, installs: list[Path]
) -> None:
    weaver = WeaverSpec(registry="model")
    with conformance_session(selected, weaver=weaver):
        with pytest.raises(SpecError, match="cannot lock"):
            with conformance_session(selected, weaver=weaver):
                pytest.fail(
                    "another session has already installed this target"
                )
    with conformance_session(selected, weaver=weaver):
        pass
    assert len(installs) == 2


def test_declared_paths_resolve_against_the_package(
    directory: Path, tmp_path: Path
) -> None:
    """A path in a config file reads as relative to that file."""
    opened = session(directory, tmp_path / "data.json")

    # Use tmp_path's anchor so Path.is_absolute() recognizes this on Windows;
    # a rooted path without a drive is not absolute to pathlib.
    absolute = str(Path(tmp_path.anchor) / "absolute" / "model")

    assert opened._resolve_path("model") == str(directory / "model")
    assert opened._resolve_path("${ROOT}/model") == str(directory / "model")
    assert opened._resolve_path(absolute) == absolute


@pytest.mark.parametrize(
    ("action", "expected_action"),
    [
        (
            {"request": {"method": "POST", "path": "/items"}},
            '{"request":{"method":"POST","path":"/items"}}',
        ),
        (
            {
                "kind": "prepared_query",
                "sql": "SELECT ${1}, ${2}",
                "parameters": [
                    {"type": "integer", "value": 7},
                    {"type": "integer", "value": -2},
                ],
            },
            '{"kind":"prepared_query","parameters":[{"type":"integer","value":7},'
            '{"type":"integer","value":-2}],"sql":"SELECT ${1}, ${2}"}',
        ),
    ],
)
def test_contract_selection_is_injected_into_the_scenario_process(
    directory: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: dict[str, object],
    expected_action: str,
) -> None:
    captured: dict[str, str] = {}

    def run(
        command: tuple[str, ...], *, cwd: Path, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        del command, cwd
        captured.update(env)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(_session, "_run_command", run)
    opened = session(directory, tmp_path / "data.json")
    scenario = replace(
        opened.spec.scenarios["inference"],
        index=3,
        action=action,
    )

    opened._execute(scenario, "http://collector")

    assert captured["OTEL_CONFORMANCE_SCENARIO_INDEX"] == "3"
    assert captured["OTEL_CONFORMANCE_SCENARIO_ACTION"] == expected_action


def test_a_missing_registry_is_a_spec_error(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Opening a session looks for weaver before it reads the registry, and
    # this is the one test here that goes in through the front door.
    monkeypatch.setattr(_session, "check_weaver", lambda: None)
    with pytest.raises(SpecError, match="no weaver registry"):
        with conformance_session(directory):
            pass


def test_a_preloaded_spec_is_not_read_again(
    directory: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = load_spec(directory)
    monkeypatch.setattr(_session, "check_weaver", lambda: None)
    monkeypatch.setattr(
        _session,
        "load_spec",
        lambda path: pytest.fail(f"reloaded {path}"),
    )

    with conformance_session(
        directory,
        data_file=tmp_path / "data.json",
        weaver=WeaverSpec(registry="model"),
        spec=spec,
    ) as opened:
        assert opened.spec is spec


def test_a_scenario_replaces_only_its_own_report(
    directory: Path, tmp_path: Path
) -> None:
    """Running one scenario mustn't discard what the others last reported."""
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "inference.json").write_text('{"run": "first"}')
    (reports / "tool_calling.json").write_text('{"run": "first"}')

    opened = session(directory, tmp_path / "data.json", report_dir=reports)
    opened._dump("inference", SimpleNamespace(_report={"run": "second"}))

    assert json.loads((reports / "inference.json").read_text()) == {
        "run": "second"
    }
    assert json.loads((reports / "tool_calling.json").read_text()) == {
        "run": "first"
    }


def test_a_complete_run_removes_only_immediate_nested_duplicates(
    directory: Path, tmp_path: Path
) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "inference.json").write_text("{}")
    (reports / "tool_calling.json").write_text("{}")
    unrelated = reports / "metadata.json"
    unrelated.write_text("{}")
    nested = reports / "old"
    nested.mkdir()
    nested_stale = nested / "inference.json"
    nested_stale.write_text("{}")
    nested_unrelated = nested / "metadata.json"
    nested_unrelated.write_text("{}")
    deep = nested / "unrelated"
    deep.mkdir()
    deep_duplicate = deep / "inference.json"
    deep_duplicate.write_text("{}")
    opened = session(directory, tmp_path / "data.json", report_dir=reports)
    opened._ran.update(opened.spec.scenarios)

    opened.close()

    assert not nested_stale.exists()
    assert unrelated.exists()
    assert nested_unrelated.exists()
    assert deep_duplicate.exists()


def test_reports_default_to_inside_the_scenario_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sibling implementations run the same scenario names; keep them apart."""
    monkeypatch.chdir(tmp_path)
    scenarios = Path("gen-ai/python/openai/opentelemetry")

    assert (
        _session._default_report_dir(scenarios)
        == scenarios / _session.DEFAULT_REPORT_DIR
    )


def test_the_default_report_dir_does_not_move_with_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pytest and a shell pick different ones; the reports land in one place."""
    scenarios = tmp_path / "gen-ai" / "python" / "openai" / "opentelemetry"
    scenarios.mkdir(parents=True)
    here = tmp_path / "here"
    here.mkdir()

    monkeypatch.chdir(tmp_path)
    from_root = _session._default_report_dir(scenarios)
    monkeypatch.chdir(here)

    assert _session._default_report_dir(scenarios) == from_root
