# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""The resolved package versions that accompany a conformance reduction."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TypedDict, cast

ARTIFACTS_FILE = "artifacts.json"
ARTIFACTS_ENV = "OTEL_CONFORMANCE_ARTIFACTS_FILE"
_ROLES = {
    "instrumentation_library",
    "instrumented_library",
    "database_driver",
    "runtime_dependency",
}
_ECOSYSTEMS = {"maven", "npm", "pypi", "go", "dotnet", "ruby", "php"}


@dataclass(frozen=True)
class ArtifactSelector:
    role: str
    ecosystem: str
    coordinate: str


class Artifact(TypedDict):
    role: str
    ecosystem: str
    coordinate: str
    version: str


def _fields(value: object, keys: set[str], where: str) -> dict[str, object]:
    if (
        not isinstance(value, dict)
        or set(cast(dict[object, object], value)) != keys
    ):
        raise ValueError(f"{where}: expected fields {', '.join(sorted(keys))}")
    return cast(dict[str, object], value)


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{where}: expected a non-empty, trimmed string")
    return value


def _selector(entry: dict[str, object], where: str) -> ArtifactSelector:
    role = _text(entry["role"], f"{where}.role")
    ecosystem = _text(entry["ecosystem"], f"{where}.ecosystem")
    coordinate = _text(entry["coordinate"], f"{where}.coordinate")
    if role not in _ROLES:
        raise ValueError(f"{where}: unsupported artifact role {role!r}")
    if ecosystem not in _ECOSYSTEMS:
        raise ValueError(
            f"{where}: unsupported artifact ecosystem {ecosystem!r}"
        )
    return ArtifactSelector(role, ecosystem, coordinate)


def _entries(value: object, where: str) -> list[object]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{where}: expected a non-empty list")
    return cast(list[object], value)


def parse_selectors(value: object, where: str) -> tuple[ArtifactSelector, ...]:
    selectors: list[ArtifactSelector] = []
    for i, item in enumerate(_entries(value, where)):
        location = f"{where}[{i}]"
        fields = _fields(item, {"role", "ecosystem", "coordinate"}, location)
        selector = _selector(fields, location)
        if selector in selectors:
            raise ValueError(
                f"{location}: duplicate artifact selector {selector}"
            )
        selectors.append(selector)
    return tuple(selectors)


# npm's lockfile records a full SemVer. Other ecosystems also use exact
# identifiers such as a PEP 440 epoch or a Go pseudo-version.
_NPM_NUMBER = r"(?:0|[1-9][0-9]*)"
_NPM_PRERELEASE = rf"(?:{_NPM_NUMBER}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_NPM_VERSION = re.compile(
    rf"{_NPM_NUMBER}\.{_NPM_NUMBER}\.{_NPM_NUMBER}"
    rf"(?:-{_NPM_PRERELEASE}(?:\.{_NPM_PRERELEASE})*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_VERSION_RANGE = re.compile(r"[\s\^~<>=|*,()\[\]]|(?:^|\.)(?:x|X|\+)(?:$|\.)")


def parse_artifacts(value: object, where: str) -> list[Artifact]:
    envelope = _fields(
        value, {"schema_version", "generated_by", "artifacts"}, where
    )
    schema = envelope["schema_version"]
    if type(schema) is not int or schema != 1:
        raise ValueError(f"{where}: unsupported schema_version {schema!r}")
    _text(envelope["generated_by"], f"{where}.generated_by")
    artifacts: dict[ArtifactSelector, Artifact] = {}
    for i, item in enumerate(
        _entries(envelope["artifacts"], f"{where}.artifacts")
    ):
        location = f"{where}.artifacts[{i}]"
        fields = _fields(
            item, {"role", "ecosystem", "coordinate", "version"}, location
        )
        selector = _selector(fields, location)
        version = _text(fields["version"], f"{location}.version")
        if selector.ecosystem == "npm":
            is_exact = _NPM_VERSION.fullmatch(version) is not None
        else:
            is_exact = not _VERSION_RANGE.search(
                version
            ) and version.lower() not in {"latest", "release", "+"}
        if not is_exact:
            raise ValueError(
                f"{location}.version: expected a resolved version, got {version!r}"
            )
        if selector in artifacts and artifacts[selector]["version"] != version:
            raise ValueError(
                f"{location}: conflicting versions for {selector}"
            )
        artifacts[selector] = Artifact(
            role=selector.role,
            ecosystem=selector.ecosystem,
            coordinate=selector.coordinate,
            version=version,
        )
    return list(artifacts.values())


def read_artifacts(path: Path) -> list[Artifact]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{path}: invalid artifact JSON: {error}") from error
    return parse_artifacts(value, str(path))


def write_artifacts(
    path: Path, generated_by: str, artifacts: list[Artifact]
) -> None:
    envelope = {
        "schema_version": 1,
        "generated_by": generated_by,
        "artifacts": artifacts,
    }
    envelope["artifacts"] = parse_artifacts(envelope, str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write((json.dumps(envelope, indent=2) + "\n").encode())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
