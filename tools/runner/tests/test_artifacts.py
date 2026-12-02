# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import json

import pytest

from opentelemetry.conformance._artifacts import (
    read_artifacts,
    write_artifacts,
)


def artifact(**fields):
    return {
        "role": "instrumentation_library",
        "ecosystem": "npm",
        "coordinate": "@opentelemetry/browser-instrumentation",
        "version": "0.9.0",
        **fields,
    }


@pytest.mark.parametrize(
    ("ecosystem", "version"),
    [
        ("npm", "1.2.3-rc.x+test.7"),
        ("maven", "2.31.1-alpha"),
        ("pypi", "1!0.65b0"),
        ("go", "v0.0.0-20240301123456-deadbeef1234"),
        ("dotnet", "1.2.3.4"),
        ("ruby", "1.2.3.pre"),
        ("php", "1.2.3"),
    ],
)
def test_resolved_versions_round_trip(tmp_path, ecosystem, version):
    path = tmp_path / "artifacts.json"
    entry = artifact(ecosystem=ecosystem, version=version)
    write_artifacts(path, "test install", [entry])
    assert json.loads(path.read_bytes()) == {
        "schema_version": 1,
        "generated_by": "test install",
        "artifacts": [entry],
    }
    assert read_artifacts(path) == [entry]


@pytest.mark.parametrize(
    "fields",
    [
        {"version": version}
        for version in (
            "^0.9.0",
            "~0.9.0",
            "0.9.x",
            "1.2",
            "latest",
            "",
            "1.0.0-01",
        )
    ]
    + [
        {"ecosystem": "maven", "version": "[1,2)"},
        {"ecosystem": "pypi", "version": ">=1.0"},
        {"ecosystem": "dotnet", "version": "2.*"},
        {"role": []},
        {"role": "unknown"},
        {"coordinate": " "},
        {"ecosystem": "other"},
        {"version": None},
        {"unexpected": 1},
    ],
)
def test_invalid_entry_cannot_replace_existing_file(tmp_path, fields):
    path = tmp_path / "artifacts.json"
    write_artifacts(path, "test install", [artifact()])
    with pytest.raises(ValueError, match=r"artifacts.json"):
        write_artifacts(path, "test install", [artifact(**fields)])
    assert read_artifacts(path) == [artifact()]


@pytest.mark.parametrize(
    "overrides",
    [{"schema_version": v} for v in (True, 1.0, 2, "1")]
    + [{"generated_by": " "}, {"artifacts": []}, {"artifacts": {}}],
)
def test_sidecar_envelope_is_validated(tmp_path, overrides):
    path = tmp_path / "artifacts.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_by": "test install",
                "artifacts": [artifact()],
                **overrides,
            }
        )
    )
    with pytest.raises(ValueError, match=r"artifacts.json"):
        read_artifacts(path)


def test_identity_has_one_resolved_version(tmp_path):
    path = tmp_path / "artifacts.json"
    write_artifacts(path, "test install", [artifact(), artifact()])
    assert read_artifacts(path) == [artifact()]
    with pytest.raises(ValueError, match="conflicting versions"):
        write_artifacts(
            path, "test install", [artifact(), artifact(version="0.10.0")]
        )
    assert read_artifacts(path) == [artifact()]
