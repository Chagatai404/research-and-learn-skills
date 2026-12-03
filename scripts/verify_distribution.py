"""Verify release checksums and the native and standalone plugin layouts."""

import argparse
import hashlib
import json
import re
import zipfile
from pathlib import Path

PLUGIN_ZIP = "research-and-learn-plugin.zip"
SKILLS_ZIP = "research-and-learn-skills.zip"
SUPPORT = "research-and-learn-support"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_checksums(dist):
    lines = (dist / "SHA256SUMS").read_text(encoding="ascii").splitlines()
    checksums = {}
    for line in lines:
        match = re.fullmatch(r"([a-f0-9]{64})  (research-and-learn-(?:plugin|skills)\.zip)", line)
        require(match, f"Invalid checksum line: {line}")
        digest, name = match.groups()
        require(name not in checksums, f"Duplicate checksum for {name}")
        checksums[name] = digest
    require(checksums.keys() == {PLUGIN_ZIP, SKILLS_ZIP}, "SHA256SUMS must cover both ZIPs")
    for name, digest in checksums.items():
        with (dist / name).open("rb") as asset:
            require(hashlib.file_digest(asset, "sha256").hexdigest() == digest, f"Checksum mismatch: {name}")


def verify_archive(bundle, expected):
    names = bundle.namelist()
    require(len(names) == len(set(names)), f"Duplicate entries in {bundle.filename}")
    require(set(names) == expected, f"Unexpected archive inventory in {bundle.filename}: {set(names) ^ expected}")
    invalid = bundle.testzip()
    require(invalid is None, f"Invalid ZIP entry: {invalid}")


def verify(dist, source, version):
    verify_checksums(dist)
    marketplace = source / "dist/marketplace"
    native_files = {
        path.relative_to(marketplace).as_posix(): path
        for path in marketplace.rglob("*") if path.is_file()
    }
    skills = {path.parent.name for path in (source / "skills").glob("*/SKILL.md")}
    require(skills, "No skills found in the source tree")
    require({name for name in native_files if re.fullmatch(r"plugin/skills/[^/]+/SKILL\.md", name)}
            == {f"plugin/skills/{skill}/SKILL.md" for skill in skills}, "Native skill inventory differs from source")

    with zipfile.ZipFile(dist / PLUGIN_ZIP) as bundle:
        verify_archive(bundle, native_files.keys())
        for name, path in native_files.items():
            require(bundle.read(name) == path.read_bytes().replace(b"\r\n", b"\n"), f"File differs: {name}")
        for manifest in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json"):
            version_in_archive = json.loads(bundle.read(f"plugin/{manifest}"))["version"]
            require(version_in_archive == version, f"{manifest} version {version_in_archive} differs from {version}")
        for catalog in (".agents/plugins/marketplace.json", ".claude-plugin/marketplace.json"):
            json.loads(bundle.read(catalog))

    support_files = {}
    for name, path in native_files.items():
        if name.startswith("plugin/") and not name.startswith("plugin/."):
            relative = name.removeprefix("plugin/")
            guide = relative.removesuffix("SKILL.md") + "GUIDE.md" if relative.endswith("/SKILL.md") else relative
            support_files[f"{SUPPORT}/{guide}"] = path
    entries = {f"research-and-learn-{skill}/SKILL.md": skill for skill in skills}
    with zipfile.ZipFile(dist / SKILLS_ZIP) as bundle:
        verify_archive(bundle, support_files.keys() | entries.keys())
        for name, path in support_files.items():
            content = path.read_bytes().replace(b"\r\n", b"\n")
            if path.suffix == ".md":
                content = content.replace(b"SKILL.md)", b"GUIDE.md)")
            require(bundle.read(name) == content, f"Standalone support file differs: {name}")
        for name, skill in entries.items():
            entry = bundle.read(name).decode("utf-8")
            require(entry.startswith(f"---\nname: research-and-learn-{skill}\n"), f"Incorrect skill name: {name}")
            require(f"../{SUPPORT}/skills/{skill}/GUIDE.md" in entry, f"Missing guide link: {name}")
    print(f"Verified {len(skills)} skills in both distributions for {version}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--dist", type=Path, help="Asset directory (defaults to SOURCE/dist)")
    args = parser.parse_args()
    verify(args.dist or args.source / "dist", args.source, args.version)
