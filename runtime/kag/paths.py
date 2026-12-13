"""Source traversal and filesystem boundaries."""

import fnmatch
import os
import stat
from pathlib import Path

# Protection is by NAME only: nothing inspects file contents. Patterns match the whole file name at
# any depth, so copies such as ``id_ed25519.txt`` are caught. "RSA", "DSA" and "key" are also ordinary
# study words: for loose names only plain-text copies count, so ``week3_rsa.tex`` stays searchable.
HARD_FILES = (
    ".env*", "*.env", "*.env.txt", ".dev.vars", "*.pem", "*.pem.*", "*.key", "*.key.txt",
    "*.p12*", "*.pfx*", "*.ppk*", "*.jks*", "*.keystore*", "*.kdbx*", "*.gpg", "*.gpg.*", "*.asc.*",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "id_xmss*",
    "*_rsa", "*_rsa.txt", "*_ecdsa", "*_ecdsa.txt", "*_ed25519", "*_ed25519.txt",
    "authorized_keys*", "known_hosts*", ".netrc*", "_netrc*", ".npmrc*", ".pypirc*", ".pgpass*",
    ".git-credentials*", ".htpasswd*", "*credential*", "*secret*",
    "*.sqlite*", "*.db", "*.lock", "*.jsonl",
)
# Lock, partial and conflict copies that other programs make. They are never documents of their own.
TRANSIENT_FILES = ("~$*", ".~lock.*", ".syncthing.*", "~syncthing~*", "*.sync-conflict-*")
HARD_DIRS = {
    ".ssh", ".aws", ".gnupg", ".gpg", ".azure", ".kube", ".docker", ".gcloud", ".password-store",
    ".git", "node_modules", ".venv", "venv", "site-packages", "target", ".next",
    "dist", "build", "__pycache__", ".cache", ".obsidian", ".trash", ".stfolder",
    ".stversions", ".wrangler",
}


def normalize(path) -> Path:
    return Path(path).expanduser().resolve()


def validate_root(root: Path):
    home = normalize(Path.home())
    if root == Path(root.anchor) or root == home:
        raise ValueError("A source cannot be a filesystem root or home directory")
    if any(part.casefold() in HARD_DIRS for part in root.parts):
        raise ValueError(f"Source is in a hard-excluded directory: {root}")
    if not root.is_dir():
        raise ValueError(f"Source is not a directory: {root}")


def validate_db(path: Path, roots=()):
    if any(path.is_relative_to(root) for root in roots):
        raise ValueError(f"KAG database must be outside registered source roots: {path}")
    if any((parent / ".obsidian").is_dir() for parent in (path, *path.parents)):
        raise ValueError(f"KAG database must be outside an Obsidian vault: {path}")


def normalize_globs(globs):
    return [pattern.replace("\\", "/").removeprefix("./").rstrip("/") for pattern in globs]


def _match_parts(parts, pattern):
    if not pattern:
        return not parts
    if pattern[0] == "**":
        return any(_match_parts(parts[index:], pattern[1:]) for index in range(len(parts) + 1))
    return bool(parts and fnmatch.fnmatchcase(parts[0], pattern[0])
                and _match_parts(parts[1:], pattern[1:]))


def matches(relpath: str, globs) -> bool:
    if os.name == "nt":
        relpath = relpath.casefold()
        globs = [pattern.casefold() for pattern in globs]
    parts = relpath.split("/")
    return any(_match_parts(parts, pattern.split("/")) if "/" in pattern
               else fnmatch.fnmatchcase(parts[-1], pattern) for pattern in globs)


def is_link(info) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def walk(root: Path, include, exclude, formats, on_error, on_protected=lambda relpath: None,
         on_conflict=lambda relpath: None):
    explicitly_included = {part.casefold() for glob in include for part in glob.split("/")}
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            if is_link(directory.lstat()) or directory.resolve() != directory:
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name.casefold()
                    if name in HARD_DIRS:
                        continue
                    suffix = Path(name).suffix.removeprefix(".")
                    path = directory / entry.name
                    relpath = path.relative_to(root).as_posix()
                    if matches(relpath, exclude):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not name.startswith(".") or name in explicitly_included:
                                pending.append(path)
                        elif fnmatch.fnmatchcase(name, "*.sync-conflict-*"):
                            on_conflict(relpath)
                        elif (suffix in formats and (not include or matches(relpath, include))
                              and not any(fnmatch.fnmatchcase(name, p) for p in TRANSIENT_FILES)):
                            if any(fnmatch.fnmatchcase(name, p) for p in HARD_FILES):
                                on_protected(relpath)
                            else:
                                yield path, relpath, suffix
                    except OSError as exc:
                        on_error(path, exc)
        except FileNotFoundError:
            continue
        except OSError as exc:
            on_error(directory, exc)
