"""Hash-checked file moves and edits for the filing journal. Nothing here overwrites an unexpected file."""

import hashlib
import os
import stat

from runtime.documents._paths import _at, _parent, _same_path, check_node

from . import vault

def _identity(info):
    return [info.st_dev, info.st_ino] if info and info.st_ino else None


def _stamp(path):
    info = check_node(path)
    if info is None or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular file: {path.name}")
    return _identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _hash(path):
    if check_node(path) is None:
        return None
    before = _stamp(path)
    with path.open("rb") as handle:
        if _identity(os.fstat(handle.fileno())) != before[0]:
            raise ValueError(f"File identity changed: {path.name}")
        checksum = hashlib.file_digest(handle, "sha256").hexdigest()
    if before != _stamp(path):
        raise ValueError(f"File changed during read: {path.name}")
    return checksum


def _info(path):
    before = _stamp(path)
    result = {"before": _hash(path), "identity": before[0]}
    if before != _stamp(path):
        raise ValueError(f"File changed during read: {path.name}")
    return result


def _transfer(source, target, expected):
    """Move one file exclusively. POSIX can leave two names after an interruption."""
    with _parent(source) as (src_fd, src_dir), _parent(target) as (dst_fd, dst_dir):
        _same_path(source.parent, src_dir)
        _same_path(target.parent, dst_dir)
        info = check_node(source)
        if _hash(source) != expected or not info:
            raise ValueError(f"Source changed: {source.name}")
        _same_path(source, info)
        if os.name == "nt":
            os.rename(source, target)
        else:
            src_name, src_options = _at(source, src_fd)
            dst_name, _ = _at(target, dst_fd)
            os.link(src_name, dst_name, src_dir_fd=src_fd, dst_dir_fd=dst_fd, follow_symlinks=False)
            _same_path(target, info)
            _same_path(source, info)
            if _hash(target) != expected:
                raise ValueError(f"File changed while being moved: {source.name}")
            os.unlink(src_name, **src_options)


def _unlink(path, expected):
    with _parent(path) as (descriptor, parent):
        info = check_node(path)
        if _hash(path) != expected or not info:
            raise ValueError(f"File changed: {path.name}")
        _same_path(path.parent, parent)
        _same_path(path, info)
        name, options = _at(path, descriptor)
        os.unlink(name, **options)


def _edit_temporary(path, receipt):
    tag = vault.digest(os.fsencode(path.name))[:12]
    return path.with_name(f".rl-filing-{receipt}-{tag}.tmp")


def _clean_edit(path, receipt):
    temporary = _edit_temporary(path, receipt)
    if (current := _hash(temporary)) is not None:
        _unlink(temporary, current)


def _replace_edit(path, content, expected, receipt):
    """Replace only the expected bytes, leaving a journal-addressable stage on interruption."""
    _clean_edit(path, receipt)
    temporary = _edit_temporary(path, receipt)
    with _parent(path) as (descriptor, parent):
        original = check_node(path)
        if original is None or _hash(path) != expected:
            raise ValueError(f"File changed since filing preview: {path.name}")
        stage, options = _at(temporary, descriptor)
        target, _ = _at(path, descriptor)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        identity = None
        try:
            with os.fdopen(os.open(stage, flags, stat.S_IMODE(original.st_mode), **options), "wb") as handle:
                identity = os.fstat(handle.fileno())
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            _same_path(temporary, identity)
            _same_path(path.parent, parent)
            _same_path(path, original)
            if _hash(path) != expected:
                raise ValueError(f"File changed since filing preview: {path.name}")
            if descriptor is None:
                os.replace(stage, target)
            else:
                os.replace(stage, target, src_dir_fd=descriptor, dst_dir_fd=descriptor)
        finally:
            current = check_node(temporary)
            if identity and current and os.path.samestat(identity, current):
                os.unlink(stage, **options)
