# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Resolve the selected npm packages in the tree installed by ``npm ci``."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import cast

from opentelemetry.conformance._artifacts import (
    ARTIFACTS_ENV,
    ARTIFACTS_FILE,
    Artifact,
    ArtifactSelector,
    write_artifacts,
)
from opentelemetry.conformance._spec import SPEC_FILE, load_spec

_PACKAGE_NAME = re.compile(r"(?:@[A-Za-z0-9._~-]+/)?[A-Za-z0-9._~-]+")


def _object(value: object, where: Path | str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{where}: expected a JSON object")
    return cast("dict[str, object]", value)


def _read(path: Path) -> dict[str, object]:
    try:
        return _object(json.loads(path.read_text(encoding="utf-8")), path)
    except json.JSONDecodeError as error:
        raise ValueError(f"{path}: {error}") from error


def _workspace(directory: Path, root: Path) -> Path:
    # A client or server target can live below the package that runs it.
    for parent in (directory, *directory.parents):
        if (parent / "package.json").is_file():
            return parent
        if parent == root:
            break
    raise ValueError(
        f"no consuming package.json between {directory} and {root}"
    )


def _package_path(name: str, workspace: Path, root: Path) -> Path:
    # Node looks in node_modules at each ancestor of the importing workspace.
    # A package's exports may hide package.json from require.resolve().
    for parent in (workspace, *workspace.parents):
        package = parent / "node_modules" / name
        if package.is_dir():
            return package
        if parent == root:
            break
    raise ValueError(
        f"{name}: no locked and installed package visible from {workspace}"
    )


def _resolve(
    selector: ArtifactSelector,
    workspace: Path,
    root: Path,
    packages: dict[str, object],
) -> Artifact:
    name = selector.coordinate
    if selector.ecosystem != "npm":
        raise ValueError(
            f"{name}: expected ecosystem npm, got {selector.ecosystem}"
        )
    if not _PACKAGE_NAME.fullmatch(name) or name.split("/")[-1] in {".", ".."}:
        raise ValueError(f"{name!r}: expected an npm package name")

    package = _package_path(name, workspace, root)
    if package.resolve() == workspace:
        raise ValueError(
            f"{name}: selected package is the consuming workspace"
        )
    key = package.relative_to(root).as_posix()
    if key not in packages:
        raise ValueError(
            f"{key}: installed package is missing from package-lock.json"
        )
    locked = _object(packages[key], key)
    if locked.get("link") is True:
        target = locked.get("resolved")
        if (
            not isinstance(target, str)
            or (root / target).resolve() != package.resolve()
        ):
            raise ValueError(
                f"{key}: installed link disagrees with package-lock.json"
            )
        locked = _object(
            packages.get(target), f"package-lock.json entry {target}"
        )

    try:
        manifest = _read(package / "package.json")
    except FileNotFoundError as error:
        raise ValueError(
            f"{key}: package.json missing after npm ci"
        ) from error
    if manifest.get("name") != name:
        raise ValueError(f"{key}/package.json: expected package name {name!r}")
    version = manifest.get("version")
    if not isinstance(version, str):
        raise ValueError(f"{key}/package.json: missing package version")
    if version != locked.get("version"):
        raise ValueError(
            f"{key}: installed version {version!r} disagrees with "
            f"package-lock.json version {locked.get('version')!r}"
        )
    return {
        "role": selector.role,
        "ecosystem": selector.ecosystem,
        "coordinate": name,
        "version": version,
    }


def record_artifacts(directory: Path, lockfile: Path) -> None:
    if not (directory / SPEC_FILE).is_file():
        return
    selectors = load_spec(directory).artifacts
    if not selectors:
        return
    packages = _object(
        _read(lockfile).get("packages"), f"{lockfile}: packages"
    )
    workspace = _workspace(directory, lockfile.parent)
    artifacts = [
        _resolve(selector, workspace, lockfile.parent, packages)
        for selector in selectors
    ]
    path = Path(
        os.environ.get(ARTIFACTS_ENV, directory / "output" / ARTIFACTS_FILE)
    )
    write_artifacts(path, "otel-conformance-js install", artifacts)
