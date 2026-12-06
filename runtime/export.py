"""Local, versioned learner profile interchange."""
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib

from runtime import contracts as C
from runtime.documents._paths import chosen_path, root_dir
from runtime.knowledge import store
from runtime.workspace.vault import DEVICES, UNSAFE, within


FORMAT = 'research-and-learn-profile'
VERSION = 1
SCHEMAS = {'legacy': C.LEGACY_PROFILE_VERSION, 'workspace': C.WORKSPACE_SCHEMA, 'scoped_groups': 1}
MAX_MEMBERS = 4096
MAX_MEMBER_BYTES = 32 << 20
MAX_BYTES = 256 << 20
# Parents precede their dependent rows. Event identity is portable; its delivery cursor is local.
TABLES = ('capability', 'alias', 'prerequisite', 'goal', 'rl_node', 'rl_alias', 'rl_group',
          'rl_group_member', 'rl_goal', 'rl_goal_target', 'prompt', 'grade', 'rl_session',
          'rl_event', 'rl_assessment', 'rl_task_decision', 'rl_proposal')
DATA_FILES = {f'{table}.json' for table in TABLES}
RUBRICS = 'private/rubrics.json'
ASSESSMENT_FIELDS = frozenset(store.ASSESSMENT_FIELDS)
CRITERION_FIELDS = frozenset(store.CRITERION_FIELDS)
ASSESSMENT_EVENTS = {'assessment.committed', 'assessment.corrected'}


def _clean_criteria(criteria):
    if not isinstance(criteria, list):
        return criteria
    return [{k: v for k, v in item.items() if k in CRITERION_FIELDS} if isinstance(item, dict) else item
            for item in criteria]


def _public_payload(text, allowed):
    """Drop fields an older host may have echoed (rubric text, expected answers) from a stored payload."""
    try:
        data = json.loads(text)
    except ValueError:
        return text
    if not isinstance(data, dict):
        return text
    data = {k: v for k, v in data.items() if allowed is None or k in allowed}
    if 'criteria' in data:
        data['criteria'] = _clean_criteria(data['criteria'])
    return C.canonical_json(data)

SNAPSHOT_PREFIX = re.compile(r'private/snapshots/([0-9a-f]{64})/(.+)')


def _json_bytes(data):
    return C.canonical_json(data).encode('utf-8')


def _digest(data):
    return sha256(data).hexdigest()


def _session_key(session_id):
    return _digest(session_id.encode('utf-8'))


def _portable_artifacts(text):
    artifacts = json.loads(text)
    for key in ('snapshot', 'images', 'vault'):
        artifacts.pop(key, None)
    return C.canonical_json(artifacts)


def _outside_vault(db, destination):
    resolved = destination.resolve()
    roots = [Path(row[0]).resolve() for row in db.execute(
        "SELECT substr(key,12) FROM rl_meta WHERE key GLOB 'projection:*' UNION "
        "SELECT json_extract(artifacts,'$.vault') FROM rl_session WHERE json_type(artifacts,'$.vault')='text'")]
    if (any(resolved.is_relative_to(root) for root in roots)
            or any((parent / '.obsidian').exists() for parent in resolved.parents)):
        raise ValueError('profile exports and private import files must be outside the vault')


def assert_profile_outside_vault(path):
    """Refuse a profile database, its sidecars or backups inside an Obsidian vault."""
    base = Path(path).resolve()
    candidates = [base, *(base.with_name(base.name + suffix) for suffix in ('-wal', '-shm', '-journal')),
                  base.parent / 'backups']
    for item in candidates:
        if any((parent / '.obsidian').exists() for parent in (item, *item.parents)):
            raise ValueError('the learner profile must be outside the Obsidian vault')


def _snapshot_hashes(manifest):
    hashes = {'vault/' + item['file']: item['sha256'] for key in ('files', 'assets') for item in manifest[key]}
    hashes.update((page['render'], page['render_sha256']) for page in manifest['pages'])
    hashes.update((image['file'], image['sha256']) for image in manifest['images'])
    return hashes


def export_bundle(db, destination, include_private=False):
    destination = chosen_path(destination)
    _outside_vault(db, destination)
    hashes = {}
    total = 0

    def write(archive, name, data):
        nonlocal total
        total += len(data)
        if len(hashes) >= MAX_MEMBERS - 1 or len(data) > MAX_MEMBER_BYTES or total > MAX_BYTES:
            raise ValueError('profile bundle exceeds size or member limits')
        archive.writestr(name, data)
        hashes[name] = _digest(data)

    # Exclusive creation protects existing files, including when two exports race.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
    fd = os.open(destination, flags, 0o600)
    try:
        with os.fdopen(fd, 'wb') as handle, ZipFile(handle, 'w', compression=ZIP_DEFLATED) as archive:
            rubrics = {}
            for table in TABLES:
                rows = []
                order = 'seq' if table == 'rl_event' else 'rowid'
                for row in db.execute(f'SELECT * FROM {table} ORDER BY {order}'):
                    record = dict(row)
                    if table == 'rl_event':
                        del record['seq']
                        if not include_private and record['kind'] in ASSESSMENT_EVENTS:
                            record['payload'] = _public_payload(record['payload'], None)
                    elif table == 'prompt':
                        rubric = record.pop('rubric')
                        if include_private and rubric:
                            rubrics[record['id']] = rubric
                    elif table == 'rl_assessment' and not include_private:
                        record['payload'] = _public_payload(record['payload'], ASSESSMENT_FIELDS)
                    elif table == 'rl_session':
                        text = record['artifacts']
                        record['artifacts'] = _portable_artifacts(text)
                        if include_private:
                            _export_snapshot(archive, write, record['id'], json.loads(text))
                    rows.append(record)
                write(archive, f'{table}.json', _json_bytes(rows))
            if include_private:
                write(archive, RUBRICS, _json_bytes(rubrics))
            manifest = {'format': FORMAT, 'version': VERSION, 'created': store.now(), 'schemas': SCHEMAS,
                        'include_private': include_private, 'graph_revision': store.graph_revision(db),
                        'members': hashes}
            manifest_data = _json_bytes(manifest)
            if len(manifest_data) > MAX_MEMBER_BYTES or total + len(manifest_data) > MAX_BYTES:
                raise ValueError('profile bundle exceeds size limit')
            archive.writestr('manifest.json', manifest_data)
        if destination.stat().st_size > MAX_BYTES:
            raise ValueError('profile bundle exceeds size limit')
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return {'status': 'exported', 'destination': str(destination), 'members': len(hashes),
            'include_private': include_private}


def _export_snapshot(archive, write, session_id, artifacts):
    if not artifacts.get('snapshot'):
        return
    from runtime.session import verify_registered_snapshot
    manifest = verify_registered_snapshot(artifacts)
    root = root_dir(artifacts['snapshot'])
    hashes = _snapshot_hashes(manifest)
    write(archive, f'private/snapshots/{_session_key(session_id)}/manifest.json', _json_bytes(manifest))
    for name, expected in sorted(hashes.items()):
        with within(root, name).open('rb') as stream:
            data = stream.read(MAX_MEMBER_BYTES + 1)
        if _digest(data) != expected:
            raise ValueError(f'snapshot changed during export: {name}')
        write(archive, f'private/snapshots/{_session_key(session_id)}/{name}', data)


def _read_member(archive, name, remaining):
    """Read one member in chunks, bounded by the bytes actually produced, never the declared size."""
    info = archive.getinfo(name)
    limit = min(MAX_MEMBER_BYTES, info.file_size)
    chunks = []
    size = 0
    with archive.open(info) as stream:
        while True:
            chunk = stream.read(min(1 << 16, limit - size + 1))
            if not chunk:
                break
            size += len(chunk)
            remaining[0] -= len(chunk)
            if size > limit or remaining[0] < 0:
                raise ValueError(f'profile bundle member {name!r} is larger than declared or exceeds the limits')
            chunks.append(chunk)
    if size != info.file_size:
        raise ValueError(f'profile bundle member {name!r} is shorter than declared')
    return b''.join(chunks)


def read_bundle(source):
    """Check layout, bounds and hashes before opening the destination profile."""
    if source.stat().st_size > MAX_BYTES:
        raise ValueError('profile bundle exceeds size limit')
    try:
        with ZipFile(source) as archive:
            entries = archive.infolist()
            names = set()
            total = 0
            for entry in entries:
                if entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED) or entry.flag_bits & 0x1:
                    raise ValueError('unsupported compression or encryption in bundle member')
                name = entry.orig_filename
                if (name.casefold() in names or name != entry.filename or entry.is_dir()
                        or stat.S_ISLNK(entry.external_attr >> 16)):
                    raise ValueError('duplicate or unsafe bundle member')
                if name not in DATA_FILES | {'manifest.json', RUBRICS}:
                    match = SNAPSHOT_PREFIX.fullmatch(name)
                    if not match or '\\' in name:
                        raise ValueError(f'unsafe or unknown bundle member {name!r}')
                    if any(part in {'', '.', '..'} or UNSAFE.search(part) or DEVICES.match(part)
                           for part in match[2].split('/')):
                        raise ValueError(f'unsafe bundle member {name!r}')
                names.add(name.casefold())
                total += entry.file_size
                if len(names) > MAX_MEMBERS or entry.file_size > MAX_MEMBER_BYTES or total > MAX_BYTES:
                    raise ValueError('profile bundle exceeds size or member limits')
            names = {entry.filename for entry in entries}
            if not (DATA_FILES | {'manifest.json'}) <= names:
                raise ValueError('profile bundle is missing required members')
            remaining = [MAX_BYTES]
            manifest = json.loads(_read_member(archive, 'manifest.json', remaining))
            if (not isinstance(manifest, dict) or manifest.get('format') != FORMAT
                    or manifest.get('version') != VERSION or manifest.get('schemas') != SCHEMAS
                    or type(manifest.get('graph_revision')) is not int or manifest['graph_revision'] < 0
                    or type(manifest.get('include_private')) is not bool
                    or not isinstance(manifest.get('members'), dict)):
                raise ValueError('unsupported profile bundle manifest')
            if names - {'manifest.json'} != set(manifest['members']):
                raise ValueError('profile bundle members do not match the manifest')
            private_names = names - DATA_FILES - {'manifest.json'}
            if (private_names and not manifest['include_private']) or (manifest['include_private'] and RUBRICS not in names):
                raise ValueError('profile bundle private members do not match the manifest')
            files = {}
            for name, expected in manifest['members'].items():
                data = _read_member(archive, name, remaining)
                if _digest(data) != expected:
                    raise ValueError(f'profile bundle hash mismatch for {name}')
                files[name] = data
    except (BadZipFile, EOFError, NotImplementedError, RecursionError, zlib.error) as error:
        raise ValueError(f'invalid profile bundle: {error}') from error
    return manifest, files


def _records(files):
    tables = {table: json.loads(files[f'{table}.json']) for table in TABLES}
    if any(not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows) for rows in tables.values()):
        raise ValueError('bundle tables must contain lists of records')
    rubrics = json.loads(files.get(RUBRICS, b'{}'))
    if (not isinstance(rubrics, dict) or any(not isinstance(text, str) for text in rubrics.values())
            or set(rubrics) - {r['id'] for r in tables['prompt']}):
        raise ValueError('invalid bundle rubric records')
    for record in tables['prompt']:
        if 'rubric' in record:
            raise ValueError('prompt rubrics must be in the private bundle member')
        record['rubric'] = rubrics.get(record['id'], '')
    snapshots = {}
    sessions = {_session_key(row['id']): row for row in tables['rl_session']}
    for name, data in files.items():
        match = SNAPSHOT_PREFIX.fullmatch(name)
        if match:
            key, relative = match.groups()
            snapshots.setdefault(key, {})[relative] = data
    for key, members in snapshots.items():
        if key not in sessions or 'manifest.json' not in members:
            raise ValueError('snapshot has no session or manifest')
        manifest = json.loads(members['manifest.json'])
        hashes = _snapshot_hashes(manifest)
        if {'manifest.json', *hashes} != set(members):
            raise ValueError('snapshot members do not match its manifest')
        artifacts = json.loads(sessions[key]['artifacts'])
        if (manifest['hash'] != artifacts.get('snapshot_hash')
                or manifest['hash'] != C.payload_hash({k: v for k, v in manifest.items() if k not in ('created', 'hash')})
                or manifest['revision'] != C.payload_hash({k: manifest[k] for k in ('notebook', 'files', 'assets')})
                or any(_digest(members[name]) != digest for name, digest in hashes.items())
                or hashes.get('vault/' + artifacts['worksheet']) != artifacts['worksheet_sha256']):
            raise ValueError('private snapshot does not match the registered evidence')
        for name in members:
            parent = Path(name).parent
            if any(str(p).replace('\\', '/') in members for p in (parent, *parent.parents)):
                raise ValueError('snapshot names collide with a directory')
    return tables, snapshots


def _table_layout(db, table):
    info = db.execute(f'PRAGMA table_info({table})').fetchall()
    columns = [r['name'] for r in info if table != 'rl_event' or r['name'] != 'seq']
    keys = ['id'] if table == 'rl_event' else [r['name'] for r in info if r['pk']]
    return columns, keys


def _insert(db, table, columns, record):
    if table == 'grade':
        # Disable legacy grade triggers for imported history; its original events arrive separately.
        db.execute("INSERT INTO rl_meta VALUES ('assessing',?)", (record['id'],))
    try:
        values = tuple(record[key] for key in columns)
        db.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})", values)
    finally:
        if table == 'grade':
            db.execute("DELETE FROM rl_meta WHERE key='assessing'")


def _merge_records(db, tables, include_private):
    result = {'added': 0, 'identical': 0, 'conflicts': [], 'tables': {}}
    new_sessions = set()
    identical_sessions = {}
    for table, records in tables.items():
        columns, keys = _table_layout(db, table)
        counts = result['tables'][table] = {'added': 0, 'identical': 0, 'conflicts': 0}
        lookup = f"SELECT {','.join(columns)} FROM {table} WHERE " + ' AND '.join(f'{key}=?' for key in keys)
        seen = set()
        for record in records:
            if (set(record) != set(columns)
                    or any(type(value) not in (str, int, float, type(None))
                           or (type(value) is float and not math.isfinite(value)) for value in record.values())):
                raise ValueError(f'invalid record in {table}')
            identity = tuple(record[key] for key in keys)
            if None in identity or identity in seen:
                raise ValueError(f'duplicate or null record identity in {table}')
            seen.add(identity)
            old = db.execute(lookup, identity).fetchone()
            if table == 'rl_session':
                record['artifacts'] = _portable_artifacts(record['artifacts'])
            if old:
                existing = dict(old)
                raw_artifacts = existing.get('artifacts')
                if table == 'prompt' and not include_private:
                    existing['rubric'] = ''
                if table == 'rl_session':
                    existing['artifacts'] = _portable_artifacts(existing['artifacts'])
                if existing == record:
                    counts['identical'] += 1
                    if table == 'rl_session':
                        identical_sessions[record['id']] = raw_artifacts
                    continue
                reason = 'record differs'
            else:
                try:
                    _insert(db, table, columns, record)
                except sqlite3.IntegrityError as error:
                    reason = str(error)
                else:
                    counts['added'] += 1
                    if table == 'rl_session':
                        new_sessions.add(record['id'])
                    if table == 'rl_event':
                        db.execute('INSERT INTO rl_outbox(event,target,updated) VALUES (?,?,?)',
                                   (record['id'], 'obsidian', record['created']))
                    continue
            counts['conflicts'] += 1
            result['conflicts'].append({'table': table, 'key': dict(zip(keys, identity)), 'reason': reason})
        for key in ('added', 'identical'):
            result[key] += counts[key]
    return result, new_sessions, identical_sessions


def _plan_snapshots(result, snapshots, new_sessions, identical):
    """Decide per session: restore a missing private snapshot, keep a matching one, flag a different one."""
    from runtime.session import verify_registered_snapshot
    restore = {ident for ident in new_sessions if _session_key(ident) in snapshots}
    preserved = []
    for ident, raw in sorted(identical.items()):
        key = _session_key(ident)
        if key not in snapshots:
            continue
        artifacts = json.loads(raw)
        registered = artifacts.get('snapshot')
        if not registered or not Path(registered).exists():
            restore.add(ident)
            continue
        try:
            local = verify_registered_snapshot(artifacts)['hash']
        except (ValueError, OSError):
            local = None
        if local == json.loads(snapshots[key]['manifest.json'])['hash']:
            preserved.append(ident)
        else:
            result['conflicts'].append({'table': 'rl_session', 'key': {'id': ident},
                                        'reason': 'a different private snapshot is already registered'})
    result['snapshots'] = {'restore': sorted(restore), 'preserved': preserved}
    return restore


def _restore_snapshots(db, root, snapshots, new_sessions):
    from runtime.session import verify_registered_snapshot
    for ident in sorted(new_sessions):
        key = _session_key(ident)
        if key not in snapshots:
            continue
        destination = root / key
        destination.mkdir()
        for name, data in snapshots[key].items():
            path = within(destination, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('xb') as stream:
                stream.write(data)
        manifest = json.loads(snapshots[key]['manifest.json'])
        stored = db.execute('SELECT artifacts FROM rl_session WHERE id=?', (ident,)).fetchone()[0]
        artifacts = json.loads(stored)
        artifacts.update(snapshot=str(destination), images=[str(within(destination, item['file']))
                                                            for item in manifest['images']])
        verify_registered_snapshot(artifacts)
        db.execute('UPDATE rl_session SET artifacts=? WHERE id=?', (C.canonical_json(artifacts), ident))


def import_bundle(db, destination, manifest, files, apply):
    """Dry-run or append records as one transaction; conflicts stop all additions."""
    try:
        tables, snapshots = _records(files)
        current = store.graph_revision(db)
        result, new_sessions, identical = _merge_records(db, tables, manifest['include_private'])
        restore = _plan_snapshots(result, snapshots, new_sessions, identical)
    except (TypeError, KeyError, AttributeError, RecursionError, OverflowError) as error:
        raise ValueError(f'invalid bundle record: {error}') from error
    result['status'] = 'conflict' if result['conflicts'] else ('applied' if apply else 'preview')
    if result['conflicts'] or not apply:
        db.rollback()
        return result
    root = None
    try:
        if restore:
            destination = chosen_path(destination)
            _outside_vault(db, destination)
            root = Path(tempfile.mkdtemp(prefix=f'{destination.name}.snapshots-', dir=destination.parent))
            _restore_snapshots(db, root, snapshots, restore)
        if result['added']:
            revision = max(manifest['graph_revision'], current + bool(current))
            db.execute("UPDATE rl_meta SET value=? WHERE key='graph_revision'", (str(revision),))
        db.commit()
    except BaseException:
        db.rollback()
        if root is not None:
            shutil.rmtree(root)
        raise
    return result
