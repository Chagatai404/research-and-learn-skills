"""Validate local paths before reading or creating document files.

Windows parent handles deny delete sharing during individual operations. External
renderers, recursive stage cleanup and separate operations still require trusted
directories. Verification describes the evidence observed during that call.
"""
import os
import re
import stat
import shutil
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ._limits import BudgetExceeded

_UNSAFE = re.compile(r'[\x00-\x1f<>:"|?*]|[ .]$')
_RESERVED = re.compile(r'(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)', re.I)


def _absolute(value):
    path = Path(value)
    if ".." in path.parts or (path.anchor and not path.is_absolute()):
        raise ValueError(f"Use a path without traversal: {path}")
    return path.absolute()


def chosen_path(value):
    """Canonicalize ancestors of an explicitly chosen boundary, then check the boundary."""
    original = _absolute(value)
    path = original.parent.resolve() / original.name
    info = check_node(path)
    if info is None:
        return path
    resolved = path.resolve(strict=True)
    canonical = check_node(resolved)
    if canonical is None or not os.path.samestat(info, canonical):
        raise ValueError(f"Path identity changed: {path}")
    return resolved


def checked_path(value):
    """Check every component of an internal path without following links."""
    path = _absolute(value)
    for node in reversed((path, *path.parents)):
        check_node(node)
    return path


def root_dir(root):
    path = chosen_path(root)
    if not path.is_dir():
        raise NotADirectoryError(path)
    return path


def check_node(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"Linked path is unsupported: {path}")
    return info


def within(root, relative):
    parts = os.fspath(relative).replace("\\", "/").split("/")
    if any(not part or part in {".", ".."} or _UNSAFE.search(part)
           or _RESERVED.match(part) for part in parts):
        raise ValueError(f"Expected a safe relative path: {relative}")
    root = checked_path(root).resolve()
    path = root
    for part in parts:
        path = path / part
        check_node(path)
    path.resolve().relative_to(root)
    return path


def _same_path(path, identity):
    checked_path(path.parent)
    current = check_node(path)
    if identity is None or current is None or not os.path.samestat(identity, current):
        raise ValueError(f"Path identity changed: {path}")


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _open_directory = _kernel.CreateFileW
    _open_directory.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _open_directory.restype = wintypes.HANDLE
    _close_handle = _kernel.CloseHandle
    _close_handle.argtypes = (wintypes.HANDLE,)
    _close_handle.restype = wintypes.BOOL


@contextmanager
def _stable_parent(parent):
    """On Windows, hold each directory without delete sharing until the operation ends."""
    if os.name != "nt":
        yield
        return
    with ExitStack() as handles:
        for node in reversed((parent, *parent.parents)):
            # OPEN_EXISTING, BACKUP_SEMANTICS and OPEN_REPARSE_POINT open the directory itself.
            handle = _open_directory(str(node), 0, 0x3, None, 3, 0x02200000, None)
            if handle == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.callback(_close_handle, handle)
            info = check_node(node)
            if info is None or not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError(node)
        yield


@contextmanager
def _parent(path):
    parent = checked_path(path.parent)
    identity = parent.stat()
    descriptor = None
    if os.open in os.supports_dir_fd:
        descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if descriptor is not None and not os.path.samestat(identity, os.fstat(descriptor)):
            raise ValueError(f"Parent identity changed: {parent}")
        with _stable_parent(parent):
            _same_path(parent, identity)
            yield descriptor, identity
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _at(path, descriptor):
    return (path.name, {"dir_fd": descriptor}) if descriptor is not None else (path, {})


def make_dirs(root, relative):
    """Create only missing components under a validated root."""
    return [node for node, _ in _create_dirs(root, relative)]


def _create_dirs(root, relative):
    base = checked_path(root).resolve(strict=True)
    target = within(base, relative)
    created = []
    node = base
    previous = base.stat()
    try:
        for name in target.relative_to(base).parts:
            node = node / name
            with _parent(node) as (descriptor, identity):
                if not os.path.samestat(previous, identity):
                    raise ValueError(f"Parent identity changed: {node.parent}")
                info = check_node(node)
                if info is None:
                    path, options = _at(node, descriptor)
                    _same_path(node.parent, identity)
                    try:
                        os.mkdir(path, mode=0o700, **options)
                    except FileExistsError:
                        pass
                    else:
                        info = os.stat(path, follow_symlinks=False, **options)
                        created.append((node, info))
                _same_path(node.parent, identity)
                current = check_node(node)
                if current is None or not stat.S_ISDIR(current.st_mode):
                    raise NotADirectoryError(node)
                if info is not None and not os.path.samestat(info, current):
                    raise ValueError(f"Directory identity changed: {node}")
                previous = current
    except (OSError, ValueError):
        remove_created_dirs(created)
        raise
    return created


def remove_created_dirs(created):
    for node, identity in reversed(created):
        _remove_if_same(node, identity, Path.rmdir)


def _remove_if_same(path, identity, remove):
    try:
        with _stable_parent(path.parent):
            _same_path(path, identity)
            remove(path)
    except (OSError, ValueError):
        pass


def read_stable(path, *, max_bytes=None, budget_label="File bytes", prefix=None):
    with _parent(path) as (descriptor, identity):
        before = check_node(path)
        if before is None or not stat.S_ISREG(before.st_mode):
            raise FileNotFoundError(path)
        if max_bytes is not None and before.st_size > max_bytes:
            raise BudgetExceeded(f"{budget_label} exceeds the limit of {max_bytes:,}: {path}")
        name, options = _at(path, descriptor)
        flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                 getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(os.open(name, flags, **options), "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError(f"Expected a regular file: {path}")
            if not os.path.samestat(before, opened):
                raise ValueError(f"File identity changed: {path}")
            size = prefix if prefix is not None else -1 if max_bytes is None else max_bytes + 1
            content = handle.read(size)
            after = check_node(path)
        _same_path(path.parent, identity)
    if max_bytes is not None and len(content) > max_bytes:
        raise BudgetExceeded(f"{budget_label} exceeds the limit of {max_bytes:,}: {path}")
    if after is None or not os.path.samestat(before, after) or (
        before.st_size, before.st_mtime_ns, before.st_ctime_ns
    ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns) or (
        opened.st_size, opened.st_mtime_ns
    ) != (after.st_size, after.st_mtime_ns) or (
        prefix is None and len(content) != after.st_size
    ):
        raise ValueError(f"File changed during read: {path}")
    return content, after.st_mtime_ns


def publish(path, content):
    """Publish complete bytes exclusively from a temporary sibling."""
    temporary = path.with_name(f".rl-{uuid.uuid4().hex}.tmp")
    with _parent(path) as (descriptor, identity):
        check_node(path)
        name, options = _at(temporary, descriptor)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        temp_identity = None
        try:
            with os.fdopen(os.open(name, flags, 0o600, **options), "wb") as handle:
                temp_identity = os.fstat(handle.fileno())
                handle.write(content)
            _same_path(path.parent, identity)
            _same_path(temporary, temp_identity)
            if os.name == "nt":
                os.rename(temporary, path)
            elif descriptor is None:
                os.link(temporary, path, follow_symlinks=False)
            else:
                os.link(name, path.name, src_dir_fd=descriptor, dst_dir_fd=descriptor, follow_symlinks=False)
            _same_path(path, temp_identity)
            return temp_identity
        finally:
            if temp_identity is not None:
                if descriptor is None:
                    _remove_if_same(temporary, temp_identity, Path.unlink)
                else:
                    try:
                        current = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                    except FileNotFoundError:
                        current = None
                    if current is not None and os.path.samestat(temp_identity, current):
                        os.unlink(name, dir_fd=descriptor)


@contextmanager
def staging_dir(parent):
    (stage, identity), = _create_dirs(parent, f".rl-stage-{uuid.uuid4().hex}")
    try:
        yield stage, identity
    finally:
        _remove_if_same(stage, identity, shutil.rmtree)


def publish_directory(stage, identity, dest):
    """Rename a completed sibling stage after reserving a new destination."""
    with _parent(dest) as (descriptor, parent_identity):
        _same_path(stage, identity)
        _same_path(dest.parent, parent_identity)
        if descriptor is None:
            os.rename(stage, dest)  # Windows refuses any existing destination.
            _same_path(dest, identity)
            return
        os.mkdir(dest.name, dir_fd=descriptor)
        reserved = os.stat(dest.name, dir_fd=descriptor, follow_symlinks=False)
        try:
            _same_path(dest, reserved)
            _same_path(dest.parent, parent_identity)
            os.rename(stage.name, dest.name, src_dir_fd=descriptor, dst_dir_fd=descriptor)
        except (OSError, ValueError):
            _remove_if_same(dest, reserved, Path.rmdir)
            raise
