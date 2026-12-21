from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

PLUGIN_ID = "processing"
SEMVER_RE = re.compile(
    r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
ROOT_FILES = (
    "__init__.py", "plugin.json", "plugin.py", "extraction.py", "routes.py",
    "services.py", "requirements.txt", "README.md",
    "desktop.py",
)
TREE_DIRS = ("templates", "static", "ui",)


def validate_manifest(manifest: dict[str, object], version: str) -> None:
    required = {
        "id", "version", "api_version", "app_requires", "execution", "entry",
        "requires", "python_requires", "route_prefix", "rpc_api_version",
        "rpc_permissions",
    }
    missing = sorted(required.difference(manifest))
    if missing:
        raise ValueError(f"plugin.json missing fields: {', '.join(missing)}")
    if manifest["id"] != PLUGIN_ID:
        raise ValueError("plugin id must be processing")
    if manifest["version"] != version:
        raise ValueError("plugin.json version differs from artifact version")
    if manifest["api_version"] != 1 or manifest["execution"] != "in_process":
        raise ValueError("processing must use Plugin API v1 in_process execution")
    if manifest["entry"] != "plugin.py":
        raise ValueError("plugin entry must be plugin.py")
    if manifest["requires"] != ["classroom"]:
        raise ValueError("processing must require classroom")
    if manifest["route_prefix"] is not None or manifest["rpc_api_version"] is not None or manifest["rpc_permissions"] != []:
        raise ValueError("in-process plugin cannot declare RPC runtime fields")


def build(version: str, root: Path) -> tuple[Path, Path]:
    if not SEMVER_RE.fullmatch(version):
        raise ValueError(f"invalid SemVer: {version}")
    source_manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    if version.split("-", 1)[0] != str(source_manifest["version"]).split("-", 1)[0]:
        raise ValueError("release base version differs from plugin.json")

    artifact = root / f"{PLUGIN_ID}-{version}.zip"
    checksum = root / f"{artifact.name}.sha256"
    artifact.unlink(missing_ok=True)
    checksum.unlink(missing_ok=True)

    with tempfile.TemporaryDirectory(prefix="processing-package-") as temp:
        package = Path(temp)
        for relative in ROOT_FILES:
            source = root / relative
            if not source.is_file():
                raise FileNotFoundError(relative)
            shutil.copy2(source, package / relative)
        for directory in TREE_DIRS:
            source = root / directory
            if not source.is_dir():
                raise FileNotFoundError(directory)
            shutil.copytree(source, package / directory)

        manifest_path = package / "plugin.json"
        packaged = json.loads(manifest_path.read_text(encoding="utf-8"))
        packaged["version"] = version
        validate_manifest(packaged, version)
        manifest_path.write_text(json.dumps(packaged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        with zipfile.ZipFile(artifact, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for source in sorted(package.rglob("*")):
                if source.is_file():
                    archive.write(source, source.relative_to(package).as_posix())

    with zipfile.ZipFile(artifact) as archive:
        names = archive.namelist()
        if names.count("plugin.json") != 1 or any(name.startswith(f"{PLUGIN_ID}/") for name in names):
            raise ValueError("invalid Registry v1 ZIP layout")
        validate_manifest(json.loads(archive.read("plugin.json")), version)

    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    checksum.write_text(f"{digest}  {artifact.name}\n", encoding="utf-8")
    return artifact, checksum


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("version")
    args = parser.parse_args()
    artifact, checksum = build(args.version, Path(__file__).resolve().parents[1])
    print(artifact.name)
    print(checksum.name)


if __name__ == "__main__":
    main()
