#!/usr/bin/env python3
"""Opt-in turn preservation and a read-only, fail-closed cutover check.

No configuration means no publication permission. See VK_TURN_GIT_PRESERVATION.md.
Subprocess output is never included in errors (Git/scanners may print secrets).
"""
import argparse
import contextlib
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

VERSION = 2
DENIED = re.compile(
    r"(^|/)(\.env(?:\..*)?|\.git|\.ssh|credentials?|secrets?|runtime|"
    r"dev_assets|attachments?|uploads?|customer[s_-]?|client[s_-]?|"
    r"invoices?|financial|account[s_-]?|private|transcripts?|rollouts?|node_modules|target)(/|$)|"
    r"(^|/)[^/]*\.private(?:\.|$)|"
    r"\.(pem|key|p12|pfx|sqlite(?:3)?|db|zip|pdf|xlsx?|csv|exe|dll|so)$", re.I
)
IDENT = re.compile(r"^[A-Za-z0-9_-]+$")
CHECKPOINT_DEADLINE = None


class Blocked(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Blocked(reason)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


INVENTORY_VERSION = 1
READINESS_TTL = 30


def canonical_inventory(items):
    require(isinstance(items, list) and items, 'empty affected repository inventory')
    result = []
    ids, paths = set(), set()
    for item in items:
        require(isinstance(item, dict) and isinstance(item.get('id'), str) and
                IDENT.fullmatch(item['id']) and isinstance(item.get('path'), str),
                'invalid affected repository identity')
        require(Path(item['path']).is_absolute(), 'affected repository path must be absolute')
        try:
            path = str(Path(item['path']).resolve(strict=True))
        except OSError:
            raise Blocked('affected repository path is unavailable') from None
        require(item['id'] not in ids and path not in paths,
                'duplicate repository identity or canonical path')
        ids.add(item['id'])
        paths.add(path)
        result.append(dict(item, path=path))
    return sorted(result, key=lambda item: item['id'])


def inventory_identity(items):
    return [dict(id=i['id'], path=i['path']) for i in canonical_inventory(items)]



def admission_binding(request):
    return digest(dict(repositories=canonical_inventory(request['repositories']),
                       session=request.get('session'), expected_branch=request.get('expected_branch'),
                       source_heads=request.get('source_heads'), launch_context=request.get('launch_context'),
                       dispatch_context=request.get('dispatch_context'),
                       require_dispatch_context=request.get('require_dispatch_context', False)))


def readiness_block(request, code, action, reason, human=False):
    return dict(version=VERSION, state='blocked', readiness_version=1,
                workspace=request.get('workspace'), turn=request.get('turn'),
                code=code, action=action, reason=reason, human_needed=human,
                provider_started=False, coverage_verified=False)


def run(args, cwd=None, env=None, data=None):
    budget = 60 if CHECKPOINT_DEADLINE is None else min(60, CHECKPOINT_DEADLINE - time.monotonic())
    require(budget > 0, 'checkpoint time budget exhausted; retry remains pending')
    try:
        result = subprocess.run(args, cwd=cwd, env=env, input=data,
                                capture_output=True, timeout=budget)
    except (OSError, subprocess.TimeoutExpired):
        raise Blocked(f"{Path(args[0]).name} unavailable or timed out") from None
    require(result.returncode == 0, f"{Path(args[0]).name} {args[1]} failed")
    return result.stdout


def sanitized_env():
    # Git subprocesses and the scanner must see the same original objects.
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(('GIT_', 'GITLEAKS_'))}
    clean.update(GIT_TERMINAL_PROMPT='0', GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1', GIT_GRAFT_FILE='/dev/null',
                 GIT_LITERAL_PATHSPECS='1')
    return clean


def git(repo, *args, env=None, data=None):
    clean = sanitized_env()
    if env:
        clean.update(env)
    try:
        return run(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false',
                    '-c', 'diff.external=', *args], repo, clean, data)
    except Blocked:
        raise Blocked(f'git {args[0]} failed or timed out') from None


def line(repo, *args):
    return git(repo, *args).decode().strip()


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        os.chmod(tmp.name, 0o600)
        tmp.write(json.dumps(value, sort_keys=True).encode())
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        raise Blocked('missing or malformed preservation state') from None


def file_state(path, algorithm, reviewed_link=None):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        require(reviewed_link is not None, 'symlink, submodule or special file requires review')
        content = os.fsencode(os.readlink(path))
        mode = '120000'
    else:
        require(stat.S_ISREG(info.st_mode), 'symlink, submodule or special file requires review')
        require(info.st_size <= 5 * 1024 * 1024, 'large file requires separate review')
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as source:
            content = source.read()
        mode = '100755' if info.st_mode & 0o111 else '100644'
    blob = hashlib.new(algorithm, b'blob ' + str(len(content)).encode() + b'\0' + content).hexdigest()
    value = [hashlib.sha256(content).hexdigest(), mode, blob]
    require(reviewed_link is None or value == reviewed_link,
            'reviewed baseline symlink changed')
    return value


def source_literal(name):
    require(isinstance(name, str) and name and
            all(part not in ['', '.', '..'] for part in name.split('/')) and
            not any(c in name for c in '*?[]\\') and all(ord(c) >= 32 for c in name) and
            not DENIED.search(name), 'reviewed symlink path or target is unsafe')


def require_source_parents(repo, name, allow_missing=False):
    parent = repo
    for part in Path(name).parts[:-1]:
        parent = parent / part
        try:
            info = parent.lstat()
        except FileNotFoundError:
            require(allow_missing, 'reviewed symlink parent is missing')
            return
        require(stat.S_ISDIR(info.st_mode),
                'source parent symlink or special directory requires review')


def reviewed_symlinks(repo, policy):
    """Only unchanged literal links/regular targets already in the reviewed base.

    This is snapshot authority, never permission to publish changed link history.
    The index must retain both entries; worktree bytes/modes are checked by snapshot.
    """
    pins = (policy or {}).get('reviewed_symlinks', [])
    require(isinstance(pins, list), 'invalid reviewed baseline symlink inventory')
    expected = {}
    if not pins:
        return expected
    base = policy['base_commit']
    require(isinstance(base, str) and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', base),
            'reviewed symlink base must be a full commit ID')
    git(repo, 'merge-base', '--is-ancestor', base, 'HEAD')
    seen = set()
    for pin in pins:
        require(isinstance(pin, dict) and set(pin) == {
                    'path', 'target', 'blob', 'mode', 'target_blob', 'target_mode', 'target_sha256'} and
                all(isinstance(value, str) for value in pin.values()),
                'invalid reviewed baseline symlink pin contract')
        name, target = pin['path'], pin['target']
        source_literal(name)
        source_literal(target)
        resolved = str(Path(name).parent / target)
        source_literal(resolved)
        require(name != resolved and name not in seen and pin['mode'] == '120000' and
                pin['target_mode'] in ['100644', '100755'],
                'invalid or duplicate reviewed baseline symlink')
        seen.add(name)
        algorithm = line(repo, 'rev-parse', '--show-object-format')
        link_bytes = os.fsencode(target)
        link_blob = hashlib.new(algorithm, b'blob ' + str(len(link_bytes)).encode() +
                                b'\0' + link_bytes).hexdigest()
        require(pin['blob'] == link_blob and
                re.fullmatch(r'[0-9a-f]{64}', pin['target_sha256']) and
                re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', pin['target_blob']),
                'invalid reviewed baseline symlink integrity pins')
        values = {name: [hashlib.sha256(link_bytes).hexdigest(), '120000', pin['blob']],
                  resolved: [pin['target_sha256'], pin['target_mode'], pin['target_blob']]}
        for path, value in values.items():
            require_source_parents(repo, path)
            for commit in [base, 'HEAD']:
                require(git(repo, 'ls-tree', '-z', commit, '--', path) ==
                        f'{value[1]} blob {value[2]}\t{path}\0'.encode(),
                        'reviewed baseline symlink or target tree changed')
            require(git(repo, 'ls-files', '--stage', '-z', '--', path) ==
                    f'{value[1]} {value[2]} 0\t{path}\0'.encode(),
                    'reviewed baseline symlink or target index changed')
            require(path not in expected or expected[path] == value,
                    'conflicting reviewed baseline symlink pins')
            expected[path] = value
    return expected


def snapshot(repo, policy=None):
    require(Path(line(repo, 'rev-parse', '--show-toplevel')).resolve() == repo,
            'repository root mismatch')
    require(line(repo, 'rev-parse', '--is-shallow-repository') == 'false',
            'shallow history cannot prove exact commit coverage')
    require(not git(repo, 'ls-files', '-u', '-z'), 'unresolved index conflicts')
    flags = git(repo, 'ls-files', '-v', '-z').split(b'\0')
    require(all(not x or x[:1] == b'H' for x in flags),
            'hidden index flags or sparse checkout requires review')
    tracked = git(repo, 'ls-files', '--cached', '-z') + git(repo, 'ls-tree', '-r', '--name-only', '-z', 'HEAD')
    untracked = git(repo, 'ls-files', '--others', '--exclude-standard', '-z')
    paths = sorted(set(os.fsdecode(p) for p in (tracked + untracked).split(b'\0') if p))
    algorithm = line(repo, 'rev-parse', '--show-object-format')
    require(algorithm in ['sha1', 'sha256'], 'unsupported repository object format')
    expected = reviewed_symlinks(repo, policy)
    # Reject even absent/deleted Gitlinks or unreviewed links in HEAD/index. A
    # missing worktree path must not silently turn their removal into source work.
    for inventory, is_tree in [(git(repo, 'ls-tree', '-r', '-z', 'HEAD'), True),
                               (git(repo, 'ls-files', '--stage', '-z'), False)]:
        for raw in inventory.split(b'\0'):
            if not raw:
                continue
            meta, name = raw.split(b'\t', 1)
            fields = meta.decode().split()
            mode, oid = fields[0], fields[2] if is_tree else fields[1]
            require(mode in ['100644', '100755'] or
                    (mode == '120000' and expected.get(os.fsdecode(name), [None, None, None])[1:] == [mode, oid]),
                    'symlink, submodule or special file requires review')
    files = {}
    for p in paths:
        require_source_parents(repo, p, allow_missing=True)
        link = expected.get(p)
        files[p] = file_state(repo / p, algorithm, link if link and link[1] == '120000' else None)
    require(all(files.get(p) == value for p, value in expected.items()),
            'reviewed baseline symlink target bytes or mode changed')
    ignored = {}
    for raw in git(repo, 'ls-files', '--others', '--ignored', '--exclude-standard', '-z').split(b'\0'):
        if raw:
            p = os.fsdecode(raw)
            s = (repo / p).lstat()
            ignored[p] = [s.st_size, s.st_mtime_ns, s.st_mode]
    index = Path(line(repo, 'rev-parse', '--path-format=absolute', '--git-path', 'index'))
    return dict(head=line(repo, 'rev-parse', 'HEAD'),
                branch=line(repo, 'symbolic-ref', '--short', 'HEAD'),
                files=files, ignored=ignored,
                status=git(repo, 'status', '--porcelain=v1', '-z', '--no-renames',
                           '--untracked-files=all').hex(),
                index=hashlib.sha256(index.read_bytes()).hexdigest() if index.exists() else None)


def require_tree_bytes(repo, snap, policy=None):
    # Clean porcelain is insufficient: clean filters, CRLF conversion and disabled
    # filemode can hide worktree bytes/modes that differ from the original tree.
    tree = {}
    reviewed = reviewed_symlinks(repo, policy)
    for raw in git(repo, 'ls-tree', '-r', '-z', snap['head']).split(b'\0'):
        if raw:
            meta, path = raw.split(b'\t', 1)
            mode, kind, oid = meta.decode().split()
            require(kind == 'blob' and (mode in ['100644', '100755'] or
                    (mode == '120000' and reviewed.get(os.fsdecode(path), [None, None, None])[1:] == [mode, oid])),
                    'non-source tree requires review')
            tree[os.fsdecode(path)] = [mode, oid]
    actual = {p: value[1:] for p, value in snap['files'].items() if value is not None}
    require(actual == tree, 'working bytes or modes differ from preserved original tree')


def eligible(paths, policy):
    excluded = [p for p in paths if DENIED.search(p) or
                p not in policy['allowed']]
    require(not excluded, 'excluded or unreviewed changed paths: ' + ', '.join(excluded))


def workflows(repo, commit):
    # Policy review covers automation dependencies, not merely workflow filenames.
    return hashlib.sha256(git(repo, 'ls-tree', '-r', commit, '--', '.github')).hexdigest()


@contextlib.contextmanager
def repo_lock(repo):
    import fcntl
    common = Path(line(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir'))
    with (common / 'vk-preservation.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Blocked('another preservation writer holds repository lock') from None
        yield


class Engine:
    def __init__(self, config, gh='gh'):
        self.config = config
        self.gh = gh
        self.root = Path(config['state_root']).resolve()
        require(self.root.is_dir(), 'state root must already exist on approved storage')
        mount = Path(config['storage_mount']).resolve()
        require(mount.is_mount() and self.root.is_relative_to(mount) and
                self.root.stat().st_dev == mount.stat().st_dev,
                'approved receipt storage is not mounted or filesystem identity differs')

    def state_path(self, request):
        require(IDENT.fullmatch(request['workspace']) and IDENT.fullmatch(request['turn']),
                'invalid workspace or turn identifier')
        return self.root / request['workspace'] / (request['turn'] + '.json')

    def policy(self, item):
        policy = self.config['repositories'].get(item['id'])
        require(policy is not None, 'repository has no approved publication policy')
        require(isinstance(policy.get('allowed'), list) and bool(policy['allowed']) and
                all(isinstance(p, str) and p and not p.startswith('/') and
                    '..' not in p.split('/') and not any(c in p for c in '*?[]\\')
                    for p in policy['allowed']),
                'publication requires an explicit reviewed file allowlist; globs are unsupported')
        repo = Path(item['path']).resolve()
        common = line(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        require(Path(common).resolve() == Path(policy['common_dir']).resolve(),
                'repository identity differs from approved policy')
        require(not self.root.is_relative_to(repo), 'receipt storage must be outside source')
        return repo, policy

    def observe(self, record, item, head=None):
        repo = Path(item['path']).resolve()
        obligations = record['obligations']
        obligation = obligations.setdefault(item['id'], dict(path=str(repo), commits=[]))
        require(obligation['path'] == str(repo), 'original repository identity changed')
        # Persist HEAD before policy/snapshot admission: a later failure cannot forget it.
        try:
            if head is None:
                head = line(repo, 'rev-parse', '--verify', 'HEAD^{commit}')
        except Blocked:
            obligation['unverifiable'] = True
            raise
        obligation['commits'] = sorted(set([*obligation['commits'], head,
                                            *item.get('required_commits', [])]))
        return obligation['commits']

    def require_obligations(self, record):
        require(record.get('version') == VERSION, 'unsupported preservation contract')
        obligations = record.get('obligations')
        require(isinstance(obligations, dict) and bool(obligations),
                'missing original preservation obligations')
        entries = {e['id']: e for e in record['repositories']}
        require(set(entries) == set(obligations), 'affected original repository inventory omitted')
        for ident, obligation in obligations.items():
            entry = entries[ident]
            require(all(isinstance(c, str) and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', c)
                        for c in obligation['commits']), 'required original commit must be a full ID')
            require(not obligation.get('unverifiable'), 'original history observation was unverifiable')
            require(obligation['path'] == entry['path'] and obligation['commits'] and
                    set(obligation['commits']) == set(entry.get('original_commits', [])) and
                    entry['before']['head'] in obligation['commits'] and
                    set(entry.get('required_commits', [])).issubset(obligation['commits']) and
                    (not entry.get('receipt') or entry['receipt']['commit'] in obligation['commits']),
                    'original preservation obligations are missing or inconsistent')

    def preflight(self, request):
        """Read-only Git-domain admission, not quota/provider or publication proof.

        Dispatch facts are supplied only by the trusted server after its own
        effective permission/toolchain checks, never as public caller authority.
        """
        try:
            inventory = canonical_inventory(request['repositories'])
            context = request.get('dispatch_context')
            if request.get('require_dispatch_context'):
                if not isinstance(context, dict) or context.get('permissions') != 'granted':
                    return readiness_block(request, 'permissions_required', 'human_permission_decision',
                                           'effective allowed-action permission is missing', True)
                if context.get('toolchain_ready') is not True:
                    return readiness_block(request, 'toolchain_unavailable', 'restore_reviewed_toolchain',
                                           'required deterministic toolchain check did not pass')
                allowed = context.get('allowed_actions', [])
                required = context.get('required_actions', [])
                if not isinstance(required, list) or not isinstance(allowed, list) or not required or not all(isinstance(a, str) for a in required + allowed) or not set(required).issubset(set(allowed)):
                    return readiness_block(request, 'permissions_required', 'human_permission_decision',
                                           'required actions are outside effective permissions', True)
                for key in ['permissions_digest', 'toolchain_digest', 'checkpoint_digest', 'profile_digest', 'ownership_fence']:
                    require(isinstance(context.get(key), str) and bool(context[key]),
                            'dispatch checkpoint or effective context is unbound')
            sources = []
            for item in inventory:
                repo, policy = self.policy(item)
                eligible(item.get('required_files', []), policy)
                for original in item.get('required_commits', []):
                    require(isinstance(original, str) and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', original),
                            'required original commit must be a full ID')
                    git(repo, 'rev-parse', '--verify', original + '^{commit}')
                eligible([os.fsdecode(p) for p in git(repo, 'ls-files', '--others', '--exclude-standard', '-z').split(b'\0') if p], policy)
                before = snapshot(repo, policy)
                require(not request.get('expected_branch') or before['branch'] == request['expected_branch'],
                        'repository branch differs from admitted owner')
                expected = request.get('source_heads', {}).get(item['id'])
                require(not expected or before['head'] == expected,
                        'repository HEAD changed after native capture')
                # Preserve the existing literal allowlist/deny boundary before
                # paying for work that cannot pass the same end/check gate.
                changed = [os.fsdecode(p[3:]) for p in bytes.fromhex(before['status']).split(b'\0') if p]
                eligible(changed, policy)
                require(before['branch'] not in ['main', 'staging'] and
                        before['branch'] not in policy.get('protected_branches', []),
                        'protected branch is never automatically published')
                require(policy.get('publication_review') and policy.get('review_expires', 0) > time.time(),
                        'publication review missing or expired')
                sources.append(dict(id=item['id'], path=item['path'], head=before['head'],
                                    branch=before['branch'], snapshot_digest=digest(before)))
            for item, source in zip(inventory, sources):
                require(digest(snapshot(*self.policy(item))) == source['snapshot_digest'],
                        'repository changed during readiness capture')
            binding = dict(workspace=request['workspace'], turn=request['turn'],
                           session=request.get('session'), config=digest(self.config),
                           launch_context=digest(request.get('launch_context')),
                           inventory_version=INVENTORY_VERSION, repositories=sources,
                           requested_inventory=inventory, source_heads=request.get('source_heads'),
                           context=context, expected_branch=request.get('expected_branch'))
            cached = request.get('readiness_receipt')
            now = time.time()
            if cached is not None:
                issued = cached.get('issued_at') if isinstance(cached, dict) else None
                expires = cached.get('valid_until') if isinstance(cached, dict) else None
                require(isinstance(cached, dict) and cached.get('readiness_version') == 1 and cached.get('binding') == digest(binding)
                        and type(issued) in (int, float) and type(expires) in (int, float)
                        and issued <= now < expires and 0 < expires - issued <= READINESS_TTL,
                        'readiness receipt is stale or its binding changed')
            return dict(version=VERSION, state='pending', readiness_version=1,
                        workspace=request['workspace'], turn=request['turn'], code='git_ready',
                        action='revalidate_under_admission_before_spawn', provider_started=False,
                        coverage_verified=False, scope='git_ownership_only',
                        provider_availability_checked=False, inventory_version=INVENTORY_VERSION,
                        inventory=inventory_identity(inventory), binding=digest(binding),
                        issued_at=now, valid_until=now + READINESS_TTL,
                        reusable=bool(request.get('require_dispatch_context')))
        except (Blocked, OSError, KeyError, ValueError) as error:
            reason = str(error) if isinstance(error, Blocked) else 'readiness IO or contract failure'
            code, action = 'git_admission_blocked', 'review_exact_admission_failure'
            if reason == 'affected repository path is unavailable':
                code, action = 'repository_unavailable', 'restore_reviewed_repository_binding'
            elif reason == 'repository has no approved publication policy':
                code, action = 'publication_policy_missing', 'review_repository_publication_policy'
            elif 'inventory' in reason or 'canonical path' in reason or 'identity' in reason:
                code, action = 'inventory_invalid', 'reconcile_exact_repository_binding'
            elif 'HEAD changed' in reason or 'branch differs' in reason:
                code, action = 'source_binding_changed', 'refresh_native_checkpoint'
            elif 'readiness receipt' in reason:
                code, action = 'readiness_stale', 'refresh_readiness_at_idle_checkpoint'
            return readiness_block(request, code, action, reason,
                                   code == 'publication_policy_missing' or 'review missing or expired' in reason)

    def validate_admission(self, request):
        record = read_json(self.state_path(request))
        require(record.get('inventory_version') == INVENTORY_VERSION and
                record.get('admitted_inventory') == inventory_identity(request['repositories']) and
                record.get('admission_binding') == admission_binding(request) and
                record['workspace'] == request['workspace'] and record['turn'] == request['turn'] and
                record.get('session') == request.get('session') and
                record.get('launch_context_digest') == digest(request.get('launch_context')) and
                record.get('config') == digest(self.config) and not record.get('admission_failure'),
                'exact versioned admission or owner binding is missing')
        self.require_obligations(record)
        for entry in record['repositories']:
            require(snapshot(*self.policy(entry)) == entry['before'],
                    'repository changed between admission and provider launch')
        return dict(version=VERSION, state='pending', workspace=request['workspace'], turn=request['turn'],
                    admission_validated=True, inventory_version=INVENTORY_VERSION,
                    admitted_inventory=record['admitted_inventory'], provider_started=False)

    def relocated_capture(self, request, record, previous=None):
        """Rebind only a proven physical move in the new local observation.

        The stored workspace branch survives a folder rename. Require both
        directions of the Git registration, all original objects, and an
        absent old folder. Never move or amend an earlier receipt.
        """
        sources = request.get('observation_sources')
        prior = record['obligations']
        if not sources or not prior or not request.get('session'):
            return {}
        invalid = 'workspace move needs matching Git registration and retained originals'
        items = request['repositories']
        by_id = {r['id']: r for r in sources}
        require(len(items) == len(sources) == len(by_id)
                and set(by_id) == {r['id'] for r in items}, invalid)
        moves = {}
        for item in items:
            rid = item['id']
            if rid not in prior:
                continue
            source = by_id[rid]
            leaf = Path(item['path'])
            new = leaf.parent.resolve(strict=True) / leaf.name
            obligation = prior[rid]
            old = Path(obligation['path'])
            if previous is not None:
                if old == new or leaf.is_symlink():
                    continue
                # Alias transitions have a separate, session-bound protocol.
                if old.parent.parent != new.parent.parent:
                    continue
            elif rid not in record.get('relocated_capture', {}):
                continue
            else:
                old = Path(record['relocated_capture'][rid]['previous'])
            prefix = request['workspace'][:4] + '-'
            require(request.get('observation_branch') and new.is_absolute()
                    and new.resolve(strict=True) == new and not leaf.parent.is_symlink()
                    and old.name == new.name == source['name']
                    and old.parent.parent == new.parent.parent
                    and all(p.parent.name.startswith(prefix) for p in (old, new))
                    and not os.path.lexists(old.parent), invalid)
            root = Path(source['path']).resolve(strict=True)
            common = root / '.git'
            admin = Path(line(new, 'rev-parse', '--absolute-git-dir')).resolve(strict=True)
            branch = 'refs/heads/' + request['observation_branch']
            require(common.is_dir() and not common.is_symlink() and admin.parent == common / 'worktrees'
                    and (new / '.git').is_file() and not (new / '.git').is_symlink()
                    and not (admin / 'gitdir').is_symlink()
                    and Path((admin / 'gitdir').read_text().strip()).resolve(strict=True) == new / '.git'
                    and Path(line(new, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve() == common
                    and line(new, 'symbolic-ref', 'HEAD') == branch, invalid)
            owners = [r.split(b'\0') for r in git(root, 'worktree', 'list', '--porcelain', '-z').split(b'\0\0')
                      if b'branch ' + branch.encode() in r.split(b'\0')]
            require(len(owners) == 1 and owners[0][0] == b'worktree ' + os.fsencode(new)
                    and not any(v.startswith((b'locked', b'prunable')) for v in owners[0]), invalid)
            binding = dict(id=rid, logical=str(new), common=str(common))
            # A newly added repository can have an explicit gap and no
            # captured original at all. Keep that gap sticky. Recording a
            # new local HEAD must never satisfy the missing original.
            require(isinstance(obligation.get('commits'), list)
                    and (obligation['commits'] or obligation.get('unverifiable') is True)
                    and obligation.get('source_binding', binding) in
                    (binding, dict(binding, logical=str(old))), invalid)
            for commit in obligation['commits']:
                require(re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit)
                        and line(new, 'rev-parse', '--verify', commit + '^{commit}') == commit, invalid)
            moves[rid] = dict(previous=str(old), current=str(new), admin=str(admin), branch=branch)
            if previous is not None:
                if not obligation['commits']:
                    obligation['missing_original_at_move'] = True
                require(previous['workspace'] == request['workspace']
                        and previous['turn'] != request['turn'], invalid)
                obligation['previous_paths'] = sorted(set(obligation.get('previous_paths', []) + [str(old)]))
                obligation.update(path=str(new), source_binding=binding)
        return moves

    def linked_capture(self, request, record, completing=False):
        """Bind interactive, unpublished capture to the native source worktree.

        Alias changes are eligible only for a single registered Git worktree.
        Never move an admitted publication inventory or edit a prior record.
        """
        source = request.get('observation_source')
        items = request['repositories']
        if not source or len(items) != 1 or not request.get('session'):
            return None
        item = items[0]
        ident = item['id']
        if ident in self.config['repositories']:
            return None
        if completing and (not record.get('linked_capture') or
                           record.get('admission_failure') != 'repository has no approved publication policy'):
            return None
        raw = Path(item['path'])
        logical = raw.parent.resolve(strict=True) / raw.name
        actual = raw.resolve(strict=True)
        prior = record['obligations'].get(ident)
        if not raw.is_symlink() and not (actual / '.git').is_file() and not completing:
            return None
        invalid = 'unproven linked checkout for original capture'
        require(source['id'] == ident and raw.is_absolute() and
                Path(source['path']).is_absolute() and
                (actual / '.git').is_file() and not (actual / '.git').is_symlink(), invalid)
        source_root = Path(source['path']).resolve(strict=True)
        require((source_root / '.git').is_dir(), invalid)
        common = (source_root / '.git').resolve(strict=True)
        admin = Path(line(actual, 'rev-parse', '--path-format=absolute', '--git-dir')).resolve(strict=True)
        require(common == source_root / '.git' and admin.parent == common / 'worktrees' and
                Path(line(actual, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve() == common and
                Path((admin / 'gitdir').read_text().strip()).resolve(strict=True) == actual / '.git' and
                not (admin / 'locked').exists(), invalid)
        branch = line(actual, 'symbolic-ref', 'HEAD')
        owners = [r.split(b'\0') for r in git(actual, 'worktree', 'list', '--porcelain', '-z').split(b'\0\0')
                  if b'branch ' + branch.encode() in r.split(b'\0')]
        require(branch.startswith('refs/heads/') and len(owners) == 1 and
                owners[0][0] == b'worktree ' + os.fsencode(actual) and
                not any(v.startswith((b'locked', b'prunable')) for v in owners[0]), invalid)
        binding = dict(id=ident, logical=str(logical), common=str(common))
        if completing:
            require(record['linked_capture'] == binding and record.get('session') == request['session']
                    and record['workspace'] == request['workspace'] and record['turn'] == request['turn']
                    and record.get('config') == digest(self.config) and not record['repositories']
                    and not record.get('observation_complete'), invalid)
        if prior and prior['path'] != str(actual):
            # Legacy ledgers name the original physical workspace leaf. Later
            # transitions must carry the exact original native binding forward.
            require(not prior.get('unverifiable') and prior.get('commits') and
                    (prior.get('source_binding') == binding or
                     ('source_binding' not in prior and prior['path'] == str(logical))), invalid)
            for commit in prior['commits']:
                require(re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit) and
                        line(actual, 'rev-parse', '--verify', commit + '^{commit}') == commit, invalid)
            prior['previous_paths'] = sorted(set(prior.get('previous_paths', []) + [prior['path']]))
            prior['path'] = str(actual)
        if prior and 'source_binding' in prior:
            require(prior['source_binding'] == binding, invalid)
        require(raw.resolve(strict=True) == actual and
                Path(line(actual, 'rev-parse', '--absolute-git-dir')).resolve(strict=True) == admin, invalid)
        return binding, dict(id=ident, path=str(actual))

    def begin(self, request):
        path = self.state_path(request)
        require(not path.exists(), 'turn already registered; do not overwrite prior evidence')
        previous = None
        if (path.parent / 'latest.json').exists():
            latest = read_json(path.parent / 'latest.json')
            previous = read_json(path.parent / (latest['turn'] + '.json'))
            require(previous.get('version') == VERSION and isinstance(previous.get('obligations'), dict),
                    'earlier turn has unsupported provenance; originals need explicit reconciliation')
        record = dict(version=VERSION, workspace=request['workspace'], turn=request['turn'],
                      state='pending', reason='turn has not reached verified preservation',
                      config=digest(self.config), repositories=[],
                      inventory_version=INVENTORY_VERSION, session=request.get('session'),
                      launch_context_digest=digest(request.get('launch_context')),
                      obligations=previous['obligations'] if previous else {})
        atomic_json(path.parent / 'latest.json', dict(turn=request['turn']))
        atomic_json(path, record)
        try:
            require(bool(request['repositories']), 'empty affected repository inventory')
            # Publish a new binding only after the entire move validates.
            candidate = copy.deepcopy(record)
            moves = self.relocated_capture(request, candidate, previous)
            if moves:
                record = candidate
                record['relocated_capture'] = moves
            capture = self.linked_capture(request, record)
            request = dict(request, repositories=canonical_inventory(request['repositories']))
            if capture:
                binding, entry = capture
                require(entry == inventory_identity(request['repositories'])[0],
                        'linked checkout changed during original capture')
                record['linked_capture'] = binding
            require(len({i['id'] for i in request['repositories']}) == len(request['repositories']),
                    'duplicate repository inventory')
            # Capture authority is the exact requested inventory, not the subset
            # admitted for publication. A policy/snapshot failure must not hide B
            # from the real completion callback after begin captured only A.
            record['observation_inventory'] = [
                dict(id=i['id'], path=str(Path(i['path']).resolve()))
                for i in request['repositories']]
            atomic_json(path, record)
            # Observe every affected original before admitting any repository. Continue
            # capture after an error so a failed multi-repository admission loses no heads.
            errors = []
            for item in request['repositories']:
                try:
                    self.observe(record, item)
                    if capture:
                        record['obligations'][item['id']]['source_binding'] = binding
                except Blocked as error:
                    errors.append(str(error))
                finally:
                    atomic_json(path, record)
            require(not errors, errors[0] if errors else '')
            require(not moves, 'workspace moved; publication requires independent review')
            for item in request['repositories']:
                repo, policy = self.policy(item)
                with repo_lock(repo):
                    before = snapshot(repo, policy)
                    require(not request.get('expected_branch') or before['branch'] == request['expected_branch'],
                            'repository branch differs from admitted owner')
                    expected = request.get('source_heads', {}).get(item['id'])
                    require(not expected or expected == before['head'],
                            'repository HEAD changed after native capture')
                    originals = self.observe(record, item)
                    require(before['head'] in originals, 'head changed during admission')
                    record['repositories'].append(dict(id=item['id'], path=str(repo),
                                                       original_commits=list(originals), before=before,
                                                       required_commits=item.get('required_commits', []),
                                                       required_files=item.get('required_files', [])))
                    atomic_json(path, record)
            self.require_obligations(record)
            record['admitted_inventory'] = inventory_identity(request['repositories'])
            record['admission_binding'] = admission_binding(request)
            atomic_json(path, record)
        except (Blocked, OSError, KeyError, ValueError) as error:
            record.update(state='blocked', reason=str(error) if isinstance(error, Blocked)
                          else 'preservation IO or contract failure')
            record['admission_failure'] = record['reason']
            atomic_json(path, record)
        return record

    def remote(self, repo, policy):
        remote = policy['remote']
        require(IDENT.fullmatch(remote) is not None, 'invalid remote name')
        require(line(repo, 'remote', 'get-url', remote) == policy['url'] and
                line(repo, 'remote', 'get-url', '--all', '--push', remote) == policy['url'],
                'missing, ambiguous or changed remote destination')
        repository = policy['repository']
        require(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository),
                'invalid GitHub repository')
        require(policy['url'] in [f'git@github.com:{repository}.git',
                                 f'https://github.com/{repository}.git'],
                'publication requires a reviewed GitHub destination')
        return remote

    def witness(self, repo, remote, branch, expected):
        raw = git(repo, 'ls-remote', '--exit-code', remote, 'refs/heads/' + branch)
        require(raw.decode().split() == [expected, 'refs/heads/' + branch],
                'remote branch does not equal preserved commit')
        with tempfile.TemporaryDirectory(dir=self.root, prefix='verify-') as folder:
            git(folder, 'init', '--bare', '--quiet', folder)
            # Independent object store: no local remote-tracking refs or objects as evidence.
            git(folder, 'fetch', '--quiet', '--no-tags', '--no-write-fetch-head',
                remote, '--recurse-submodules=no',
                f'refs/heads/{branch}:refs/heads/witness')
            require(line(folder, 'rev-parse', 'refs/heads/witness') == expected,
                    'fresh remote fetch differs from preserved commit')
            tree = line(folder, 'rev-parse', expected + '^{tree}')
            require(tree == line(repo, 'rev-parse', expected + '^{tree}'),
                    'fresh remote tree differs from preserved tree')
            git(folder, 'fsck', '--no-dangling')
        return dict(commit=expected, tree=tree, ref='refs/heads/' + branch,
                    observed_at=time.time(), proof='exact-history-fresh-fetch')

    def prs(self, policy, branch):
        return json.loads(run([self.gh, 'pr', 'list', '--repo', policy['repository'],
                               '--head', branch, '--state', 'open', '--json',
                               'number,url,headRefName,headRefOid,baseRefName,isDraft']).decode())

    def verify_pr(self, policy, branch, head, number):
        pr = json.loads(run([self.gh, 'pr', 'view', str(number), '--repo', policy['repository'],
                             '--json', 'number,url,headRefName,headRefOid,baseRefName,state,isDraft,headRepository,headRepositoryOwner']).decode())
        require(pr['headRepository']['name'] == policy['repository'].split('/')[1] and
                pr['headRepositoryOwner']['login'].lower() == policy['repository'].split('/')[0].lower(),
                'PR head belongs to a different repository')
        require(pr['state'] == 'OPEN' and pr['headRefName'] == branch and
                pr['headRefOid'] == head and pr['baseRefName'] == policy['base_branch'],
                'PR does not cover the verified branch commit and base')
        return pr

    def outgoing_objects(self, repo, policy, head):
        base = policy['base_commit']
        git(repo, 'merge-base', '--is-ancestor', base, head)
        seen = set()
        for commit in line(repo, 'rev-list', base + '..' + head).splitlines():
            # Raw original commit messages are published too; scan them without log formatting.
            yield git(repo, 'cat-file', 'commit', commit)
            paths = [os.fsdecode(p) for p in git(repo, 'diff-tree', '--root', '-m',
                     '--no-commit-id', '--name-only', '-r', '-z', commit).split(b'\0') if p]
            eligible(paths, policy)
            if not paths:
                continue
            for raw in git(repo, 'ls-tree', '-r', '-z', commit, '--', *paths).split(b'\0'):
                if not raw:
                    continue
                meta, _ = raw.split(b'\t', 1)
                mode, kind, oid = meta.decode().split()
                require(mode in ['100644', '100755'] and kind == 'blob',
                        'outgoing symlink or submodule history requires review')
                require(int(line(repo, 'cat-file', '-s', oid)) <= 5 * 1024 * 1024,
                        'large outgoing blob requires review')
                if oid in seen:
                    continue
                seen.add(oid)
                content = git(repo, 'cat-file', 'blob', oid)
                require(b'\0' not in content, 'binary outgoing history requires review')
                try:
                    content.decode('utf-8')
                except UnicodeDecodeError:
                    raise Blocked('non-text outgoing history requires review') from None
                yield content

    def scan(self, repo, policy, head):
        scanner = Path(self.config['scanner'])
        require(scanner.is_absolute() and
                hashlib.sha256(scanner.read_bytes()).hexdigest() == self.config['scanner_sha256'],
                'approved secret scanner missing or changed')
        # No rendered diffs, filenames, local attributes/drivers, replacement refs or
        # repository scanner config participate. stdin scans complete original blobs,
        # including intermediate revisions and bytes inherited from an unchanged base.
        with tempfile.NamedTemporaryFile(dir=self.root, suffix='.toml') as config:
            config.write(b'[extend]\nuseDefault = true\n')
            config.flush()
            for content in self.outgoing_objects(repo, policy, head):
                run([str(scanner), 'stdin', '--config', config.name,
                     '--no-banner', '--redact', '--ignore-gitleaks-allow',
                     '--gitleaks-ignore-path', '/dev/null'],
                    cwd=self.root, env=sanitized_env(), data=content)

    def commit(self, repo, policy, snap, turn, remember):
        index = Path(line(repo, 'rev-parse', '--path-format=absolute', '--git-path', 'index'))
        lock = index.with_name(index.name + '.lock')
        try:
            fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise Blocked('Git index is locked by another writer') from None
        # Keep a kernel reference through pathname replacement and cleanup so
        # the owned inode cannot be freed/reused by a later writer.
        lock_lease = os.dup(fd)
        owned_lock = os.fstat(lock_lease)
        try:
            with os.fdopen(fd, 'wb') as output, tempfile.TemporaryDirectory(dir=self.root) as folder:
                env = {'GIT_INDEX_FILE': str(Path(folder) / 'index')}
                git(repo, 'read-tree', snap['head'], env=env)
                original = {}
                for raw in git(repo, 'ls-tree', '-r', '-z', snap['head']).split(b'\0'):
                    if raw:
                        meta, name = raw.split(b'\t', 1)
                        mode, kind, oid = meta.decode().split()
                        original[os.fsdecode(name)] = [mode, oid]
                for p, value in snap['files'].items():
                    # read-tree already retains exact unchanged baseline objects,
                    # including reviewed literal links. Never dereference those
                    # links or rewrite unchanged baseline assets as new source.
                    if value is not None and value[1:] == original.get(p):
                        continue
                    if value is None:
                        git(repo, 'update-index', '--force-remove', '--', p, env=env)
                    else:
                        require(value[1] in ['100644', '100755'],
                                'changed symlink or special source requires review')
                        content = (repo / p).read_bytes()
                        require(hashlib.sha256(content).hexdigest() == value[0],
                                'concurrent writer changed file bytes during snapshot')
                        require(b'\0' not in content, 'binary source requires separate review')
                        try:
                            content.decode('utf-8')
                        except UnicodeDecodeError:
                            raise Blocked('non-text source requires separate review') from None
                        blob = git(repo, 'hash-object', '-w', '--no-filters', '--stdin',
                                   data=content).decode().strip()
                        git(repo, 'update-index', '--add', '--cacheinfo', value[1], blob, p, env=env)
                tree = git(repo, 'write-tree', env=env).decode().strip()
                require(tree != line(repo, 'rev-parse', snap['head'] + '^{tree}'),
                        'index-only changes require review; no empty commit created')
                head = git(repo, 'commit-tree', tree, '-p', snap['head'],
                           data=f'Preserve agent turn {turn}\n'.encode()).decode().strip()
                self.scan(repo, policy, head)
                require(snapshot(repo, policy) == snap, 'concurrent writer changed snapshot during commit')
                # Write-ahead original obligation precedes exposing the new branch head.
                remember(head)
                output.write(Path(env['GIT_INDEX_FILE']).read_bytes())
                output.flush()
                os.fsync(output.fileno())
                git(repo, 'update-ref', 'refs/heads/' + snap['branch'], head, snap['head'])
            os.replace(lock, index)
            return head
        finally:
            # os.replace releases our pathname. Another writer may already own
            # a new index.lock there; never delete its file during our cleanup.
            try:
                current_lock = lock.lstat() if lock.exists() else None
                if current_lock and (current_lock.st_dev, current_lock.st_ino) == (owned_lock.st_dev, owned_lock.st_ino):
                    lock.unlink()
            finally:
                os.close(lock_lease)

    def update_handoff(self, repo, policy, before, snap, turn, required=False):
        """Append bounded content metadata only to the explicitly reviewed document.

        User documentation is retained. Retries reuse the same content marker;
        the generated document cannot trigger a further changed-content handoff.
        """
        name = policy.get('handoff_file')
        changes = {p: value for p, value in snap['files'].items()
                   if p != name and value != before['files'].get(p)}
        changes.update({p: None for p in before['files'] if p != name and p not in snap['files']})
        if not changes:
            return snap
        require(name is not None or not required,
                'changed-content checkpoint requires a reviewed handoff_file destination')
        if name is None:
            return snap  # Preserve compatibility with the separately used PR223 end hook.
        require(isinstance(name, str) and name in policy['allowed'],
                'automatic handoff needs a literal reviewed destination')
        eligible([name], policy)
        require(not name.startswith('.github/'), 'automatic handoff cannot change publication automation')
        require(all(ord(c) >= 32 for c in name), 'invalid handoff destination')
        eligible(changes, policy)
        marker = '<!-- vk-github-sync ' + turn + ' ' + digest(changes) + ' -->'
        require(name not in snap['ignored'], 'handoff destination is ignored; excluded files are not Git-protected')
        require(not snap['files'].get(name) or snap['files'][name][1] in ['100644', '100755'],
                'handoff destination must be a regular file')
        target = repo / name
        # Parent traversal and symlinks cannot redirect this write outside the owner.
        require(target.parent.resolve().is_relative_to(repo) and target.parent.is_dir(),
                'handoff parent is unavailable or outside repository')
        old = target.read_bytes() if name in snap['files'] and snap['files'][name] is not None else b''
        require(len(old) <= 5 * 1024 * 1024 and b'\0' not in old, 'handoff must be bounded text')
        old.decode('utf-8')
        if marker.encode() in old:
            return snap
        lines = [marker, '## Automatic GitHub checkpoint', '', 'Turn: `' + turn + '`.',
                 'Changed eligible content since turn admission:', '']
        for path, value in sorted(changes.items()):
            status = 'deleted' if value is None else ('added' if not before['files'].get(path) else 'modified')
            lines.append('- ' + json.dumps(path, ensure_ascii=True) + ': ' + status +
                         ('.' if value is None else '; SHA-256 `' + value[0] + '`.'))
        lines += ['', 'Excluded files are not Git-protected. Merge requires explicit approval.', '']
        addition = ('\n\n' + '\n'.join(lines)).encode()
        require(len(old) + len(addition) <= 5 * 1024 * 1024, 'handoff exceeds bounded text limit')
        require(snapshot(repo, policy) == snap, 'workspace changed before handoff update')
        flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW
        if not old and not target.exists():
            flags |= os.O_CREAT | os.O_EXCL
        with os.fdopen(os.open(target, flags, 0o644), 'ab') as document:
            document.write(addition)
            document.flush()
            os.fsync(document.fileno())
        current = snapshot(repo, policy)
        require({k: v for k, v in current['files'].items() if k != name} ==
                {k: v for k, v in snap['files'].items() if k != name} and
                all(current[k] == snap[k] for k in ['head', 'branch', 'ignored', 'index']) and
                target.read_bytes() == old + addition,
                'concurrent writer changed content during handoff update')
        return current

    def preserve_repo(self, entry, policy, request, remember):
        repo = Path(entry['path'])
        before = entry['before']
        snap = snapshot(repo, policy)
        require(snap['branch'] == before['branch'], 'branch changed during turn')
        require(snap['branch'] not in ['main', 'staging'] and
                snap['branch'] not in policy.get('protected_branches', []),
                'protected branch is never automatically published')
        require(snap['ignored'] == before['ignored'],
                'ignored files changed; excluded work is not Git-protected')
        self.remote(repo, policy)
        remote = policy['url']
        eligible(entry.get('required_files', []), policy)
        require(all(p in snap['files'] and snap['files'][p] is not None
                    for p in entry.get('required_files', [])),
                'required affected file is missing, ignored or unverifiable')
        base = policy['base_commit']
        git(repo, 'merge-base', '--is-ancestor', base, snap['head'])
        git(repo, 'merge-base', '--is-ancestor', before['head'], snap['head'])
        for required in entry['original_commits']:
            require(re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', required),
                    'required original commit must be a full ID')
            git(repo, 'merge-base', '--is-ancestor', required, snap['head'])
        require(re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', base), 'reviewed base must be a full commit ID')
        status_paths = [os.fsdecode(p[3:]) for p in bytes.fromhex(snap['status']).split(b'\0') if p]
        eligible(status_paths, policy)
        # The configured review is an operator assessment of Actions and external automation.
        require(policy.get('publication_review') and policy.get('review_expires', 0) > time.time()
                and policy['workflow_digest'] == workflows(repo, base),
                'publication automation review absent or stale')
        require(workflows(repo, snap['head']) == policy['workflow_digest'] and
                not any(p.startswith('.github/') for p in status_paths),
                'automation changed since publication review')
        require(git(repo, 'ls-remote', '--exit-code', remote,
                    'refs/heads/' + policy['base_branch']).decode().split() ==
                [base, 'refs/heads/' + policy['base_branch']],
                'remote integration base moved since publication review')
        automation_branch = policy['automation_branch']
        require(git(repo, 'ls-remote', '--exit-code', remote,
                    'refs/heads/' + automation_branch).decode().split() ==
                [policy['automation_commit'], 'refs/heads/' + automation_branch],
                'remote automation source moved since publication review')
        require(workflows(repo, policy['automation_commit']) == policy['automation_workflow_digest'],
                'automation source digest differs from review')
        snap = self.update_handoff(repo, policy, before, snap, request['turn'],
                                   required=request.get('handoff_required') is True)
        changed = bool(snap['status']) or snap['head'] != before['head']
        if snap['status']:
            head = self.commit(repo, policy, snap, request['turn'], remember)
        else:
            head = snap['head']
            self.scan(repo, policy, head)
        stable = snapshot(repo, policy)
        index_path = Path(line(repo, 'rev-parse', '--path-format=absolute', '--git-path', 'index'))
        require(not index_path.with_name(index_path.name + '.lock').exists(),
                'Git index became locked by another writer; checkpoint remains pending')
        require(not stable['status'], 'worktree or index remains dirty after commit')
        require(stable['head'] == head, 'original head changed during preservation')
        require_tree_bytes(repo, stable, policy)
        prs = self.prs(policy, stable['branch'])
        require(len(prs) <= 1, 'ambiguous existing pull requests')
        if prs:
            # Confirm destination/base before a push can trigger existing-PR automation.
            self.verify_pr(policy, stable['branch'], prs[0]['headRefOid'], prs[0]['number'])
        if changed:
            require(policy['review_expires'] > time.time(), 'publication review expired before push')
            for branch, reviewed in [(policy['base_branch'], base),
                                     (policy['automation_branch'], policy['automation_commit'])]:
                require(git(repo, 'ls-remote', '--exit-code', remote,
                            'refs/heads/' + branch).decode().split() == [reviewed, 'refs/heads/' + branch],
                        'reviewed automation or integration ref moved before push')
            require(snapshot(repo, policy) == stable, 'workspace changed before publication')
            # Normal push only. Uncertain failure stays blocked and retry rechecks remote state.
            git(repo, 'push', '--porcelain', '--no-follow-tags', '--no-mirror',
                '--recurse-submodules=no', remote, f'{head}:refs/heads/{stable["branch"]}')
        # A fresh read-only branch at the reviewed base needs no new branch or PR.
        witness_branch = policy['base_branch'] if not changed and head == base and not prs else stable['branch']
        witness = self.witness(repo, remote, witness_branch, head)
        if changed and not prs:
            require(head != base, 'no changes against reviewed base; no PR created')
            run([self.gh, 'pr', 'create', '--repo', policy['repository'], '--draft',
                 '--base', policy['base_branch'], '--head', stable['branch'],
                 '--title', 'Preserve agent turn ' + request['turn'], '--body',
                 'Automatic eligible repository preservation. Exact remote coverage is verified '
                 'separately. Excluded files are not Git-protected. No merge or deployment approval.'])
            prs = self.prs(policy, stable['branch'])
            require(len(prs) == 1 and prs[0]['isDraft'], 'new draft PR not independently confirmed')
        if prs:
            witness['pr'] = self.verify_pr(policy, stable['branch'], head, prs[0]['number'])
        elif changed:
            raise Blocked('changed work has no covering PR')
        require(snapshot(repo, policy) == stable, 'workspace changed after remote verification')
        return dict(**witness, after=stable, changed=changed,
                    ignored_not_git_protected=sorted(stable['ignored']))

    def observe_finished(self, request):
        """Record original heads before another admitted turn can rewrite ancestry.

        This records obligations only, never a writer fence or remote coverage.
        """
        path = self.state_path(request)
        record = read_json(path)
        require(record['version'] == VERSION and record['workspace'] == request['workspace'] and
                record['turn'] == request['turn'], 'completion observation owner differs from admitted turn')
        if record.get('relocated_capture'):
            require(record.get('admission_failure') == 'workspace moved; publication requires independent review'
                    and record.get('config') == digest(self.config) and not record['repositories']
                    and self.relocated_capture(request, record) == record['relocated_capture'],
                    'relocated observation binding changed')
        capture = self.linked_capture(request, record, completing=True)
        try:
            request = dict(request, repositories=canonical_inventory(request['repositories']))
        except (Blocked, OSError):
            raise Blocked('affected repository inventory differs from admitted turn') from None
        inventory = sorted(record.get('observation_inventory', record['repositories']), key=lambda i: i['id'])
        require('session' not in record or record['session'] == request.get('session'),
                'completion owner session changed')
        if capture:
            binding, destination = capture
            require(len(inventory) == 1 and inventory[0]['id'] == binding['id'] and
                    record['obligations'][binding['id']].get('source_binding') == binding,
                    'completion source binding changed')
            inventory = [destination]
        require(inventory and [(e['id'], e['path']) for e in inventory] ==
                [(i['id'], str(Path(i['path']).resolve())) for i in request['repositories']],
                'affected repository inventory differs from admitted turn')
        # Publication review/config changes still block end/check, but cannot
        # prevent original capture for this already registered exact inventory.
        for entry in inventory:
            require(entry['id'] in record['obligations'] and
                    record['obligations'][entry['id']]['path'] == entry['path'],
                    'completion observation has no matching original obligation')
        record['observation_complete'] = False
        record['terminal_inventory_version'] = INVENTORY_VERSION
        record['terminal_inventory'] = inventory_identity(request['repositories'])
        record['terminal_sources'] = []
        try:
            for entry in inventory:
                head = line(Path(entry['path']), 'rev-parse', '--verify', 'HEAD^{commit}')
                originals = self.observe(record, entry, head)
                record['terminal_sources'].append(dict(id=entry['id'], path=entry['path'], head=head,
                    branch=line(Path(entry['path']), 'symbolic-ref', '--short', 'HEAD')))
                for admitted in record['repositories']:
                    if admitted['id'] == entry['id']:
                        admitted['original_commits'] = list(originals)
                atomic_json(path, record)
            require(all(not record['obligations'][e['id']].get('unverifiable') for e in inventory),
                    'completed original history observation was unverifiable')
            record['observation_complete'] = True
        except (Blocked, OSError, KeyError, ValueError):
            for entry in inventory:
                record['obligations'][entry['id']]['unverifiable'] = True
            record.update(state='blocked', reason='completed original history observation failed')
        atomic_json(path, record)
        if record['observation_complete'] and record.get('admission_failure'):
            # ACK only durable head capture. The stored admission remains blocked;
            # no snapshot, remote proof, policy grant or green receipt is invented.
            return dict(version=VERSION, workspace=record['workspace'], turn=record['turn'],
                        state='pending', observation_complete=True,
                        reason='completed original heads durably observed; publication admission remains blocked',
                        admission_failure=record['admission_failure'])
        return record

    def checkpoint(self, request):
        # Queued turns get scoped coverage at a later idle boundary. This does
        # not certify the latest workspace/controller boundary.
        global CHECKPOINT_DEADLINE
        CHECKPOINT_DEADLINE = time.monotonic() + 90
        try:
            return self.end(request, checkpoint=True)
        finally:
            CHECKPOINT_DEADLINE = None

    def end(self, request, checkpoint=False):
        request = dict(request, repositories=canonical_inventory(request['repositories']))
        path = self.state_path(request)
        record = read_json(path)
        if record.get('admission_failure') == 'repository has no approved publication policy' and record.get('observation_complete') is True:
            capture = (record.get('terminal_inventory') if record.get('linked_capture') else
                       record.get('observation_inventory') or record.get('reconciled_observation_inventory'))
            require(record['version'] == VERSION and record['workspace'] == request['workspace'] and
                    record['turn'] == request['turn'] and capture and sorted(capture, key=lambda i: i['id']) ==
                    [dict(id=i['id'], path=str(Path(i['path']).resolve())) for i in request['repositories']],
                    'awaiting-policy owner or inventory differs from registered capture')
            return dict(version=VERSION, workspace=record['workspace'], turn=record['turn'],
                        state='pending', observation_complete=True, publication_pending=True,
                        admission_failure=record['admission_failure'],
                        reason='original heads retained; publication awaits a reviewed repository policy')
        require(not record.get('admission_failure'),
                'turn admission blocked: ' + str(record.get('admission_failure')))
        self.require_obligations(record)
        require(bool(request['repositories']) and bool(record['repositories']),
                'empty affected repository inventory')
        require(checkpoint or read_json(path.parent / 'latest.json')['turn'] == request['turn'],
                'a newer turn is pending; earlier turn cannot certify the workspace')
        require(record['config'] == digest(self.config), 'policy changed after turn admission')
        require([(e['id'], e['path'], e.get('required_commits', []), e.get('required_files', [])) for e in sorted(record['repositories'], key=lambda i: i['id'])] ==
                [(i['id'], str(Path(i['path']).resolve()), i.get('required_commits', []), i.get('required_files', [])) for i in request['repositories']],
                'affected repository inventory differs from admitted turn')
        record.update(state='pending', reason='preservation in progress', checkpoint_only=checkpoint)
        atomic_json(path, record)
        try:
            require(request.get('writers_fenced') is True, 'writers are not fenced')
            errors = []
            for entry in record['repositories']:
                try:
                    entry['original_commits'] = list(self.observe(record, entry))
                except (Blocked, OSError, KeyError, ValueError) as error:
                    errors.append(str(error) if isinstance(error, Blocked)
                                  else 'original history observation was unverifiable')
                finally:
                    atomic_json(path, record)
            require(not errors, errors[0] if errors else '')
            for entry in record['repositories']:
                repo, policy = self.policy(entry)
                with repo_lock(repo):
                    def remember(head):
                        entry['original_commits'] = list(self.observe(record, entry, head))
                        atomic_json(path, record)

                    # Verify prior success first on retry; no duplicate commits or PR creation.
                    if checkpoint and entry.get('receipt') and snapshot(repo, policy) != entry['receipt']['after']:
                        # Retain the prior proof. preserve_repo still requires every
                        # observed original as ancestry before refreshing coverage.
                        entry.setdefault('receipt_history', []).append(entry.pop('receipt'))
                        atomic_json(path, record)
                    if entry.get('receipt'):
                        self.check_repo(entry, policy)
                    else:
                        entry['receipt'] = self.preserve_repo(entry, policy, request, remember)
                    entry['original_commits'] = list(self.observe(record, entry))
                    atomic_json(path, record)
            self.require_obligations(record)
            for entry in record['repositories']:
                require(snapshot(*self.policy(entry)) == entry['receipt']['after'],
                        'earlier repository changed while another repository was preserved')
            require(checkpoint or read_json(path.parent / 'latest.json')['turn'] == request['turn'],
                    'newer turn admitted during preservation')
            record.update(state='verified', reason='eligible work has exact remote commit coverage',
                          outcome=request.get('outcome', 'unknown'))
        except (Blocked, OSError, KeyError, ValueError) as error:
            record.update(state='blocked', reason=str(error) if isinstance(error, Blocked)
                          else 'preservation IO or contract failure')
        if record['state'] == 'blocked':
            for entry in record['repositories']:
                try:
                    entry['original_commits'] = list(self.observe(record, entry))
                except (Blocked, OSError, KeyError, ValueError):
                    record.update(state='blocked', reason='original history observation was unverifiable')
        atomic_json(path, record)
        return record

    def check_repo(self, entry, policy):
        repo = Path(entry['path'])
        receipt = entry['receipt']
        require(isinstance(receipt.get('changed'), bool) and
                (not receipt['changed'] or 'pr' in receipt),
                'changed preservation receipt has no covering PR')
        eligible(entry.get('required_files', []), policy)
        require(all(p in receipt['after']['files'] and receipt['after']['files'][p] is not None
                    for p in entry.get('required_files', [])),
                'required affected file is missing, ignored or unverifiable')
        require(snapshot(repo, policy) == receipt['after'], 'workspace changed after earlier receipt')
        require_tree_bytes(repo, receipt['after'], policy)
        require(receipt.get('proof') == 'exact-history-fresh-fetch',
                'source-only checkpoint is not an exact-history preservation receipt')
        for required in entry['original_commits']:
            git(repo, 'merge-base', '--is-ancestor', required, receipt['commit'])
        self.scan(repo, policy, receipt['commit'])
        self.remote(repo, policy)
        remote = policy['url']
        self.witness(repo, remote, receipt['ref'].removeprefix('refs/heads/'), receipt['commit'])
        if 'pr' in receipt:
            self.verify_pr(policy, receipt['after']['branch'], receipt['commit'], receipt['pr']['number'])
        require(snapshot(repo, policy) == receipt['after'], 'workspace changed during fresh verification')

    def check(self, request):
        request = dict(request, repositories=canonical_inventory(request['repositories']))
        # Never repairs or publishes. Caller supplies the full expected affected-work inventory.
        require(request.get('writers_fenced') is True, 'writers are not fenced')
        require(request.get('repositories'), 'empty affected repository inventory')
        path = self.state_path(request)
        record = read_json(path)
        require(read_json(path.parent / 'latest.json')['turn'] == request['turn'],
                'newer turn has invalidated the earlier receipt')
        require(record['version'] == VERSION and record['workspace'] == request['workspace'] and
                record['turn'] == request['turn'] and record['state'] == 'verified',
                'turn preservation is pending, blocked or unsupported')
        self.require_obligations(record)
        require(record['config'] == digest(self.config), 'policy differs from preservation receipt')
        require([(e['id'], e['path'], e.get('required_commits', []), e.get('required_files', [])) for e in sorted(record['repositories'], key=lambda i: i['id'])] ==
                [(i['id'], str(Path(i['path']).resolve()), i.get('required_commits', []), i.get('required_files', [])) for i in request['repositories']],
                'affected repository inventory differs from receipt')
        for entry in record['repositories']:
            repo, policy = self.policy(entry)
            with repo_lock(repo):
                try:
                    self.check_repo(entry, policy)
                except Blocked as error:
                    raise Blocked(f"workspace {request['workspace']}, repository {repo}: {error}") from None
        for entry in record['repositories']:
            require(snapshot(*self.policy(entry)) == entry['receipt']['after'],
                    'earlier repository changed while another repository was checked')
        require(read_json(path.parent / 'latest.json')['turn'] == request['turn'],
                'newer turn admitted during verification')
        require(read_json(self.state_path(request)) == record,
                'preservation state changed during verification')
        return dict(version=VERSION, state='verified', workspace=request['workspace'],
                    turn=request['turn'], scope='eligible-repository-work-only',
                    checked_at=time.time(), receipt_digest=digest(record),
                    repositories=record['repositories'])


    def block(self, request):
        # Runtime visibility/persistence failure must not leave a green controller receipt.
        path = self.state_path(request)
        record = read_json(path)
        require(record['workspace'] == request['workspace'] and record['turn'] == request['turn'],
                'receipt identity mismatch')
        record.update(state='blocked', reason=request.get('reason', 'runtime could not persist preservation status'))
        atomic_json(path, record)
        return record

    def check_all(self, request):
        require(request.get('writers_fenced') is True, 'controller writers are not fenced')
        require(bool(request.get('turns')), 'empty affected turn inventory')
        results = []
        for turn in request['turns']:
            results.append(self.check(dict(turn, writers_fenced=True)))
        for result in results:
            current = read_json(self.state_path(result))
            require(read_json(self.state_path(result).parent / 'latest.json')['turn'] == result['turn'] and
                    current['state'] == 'verified' and digest(current) == result['receipt_digest'],
                    f"workspace {result['workspace']} preservation changed during batch check")
            for entry in result['repositories']:
                require(snapshot(*self.policy(entry)) == entry['receipt']['after'],
                        'affected workspace changed during controller batch check')
        return dict(version=VERSION, state='verified', scope='eligible-repository-work-only',
                    checked_at=time.time(), turns=results)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['begin', 'end', 'checkpoint', 'observe-finished', 'check', 'check-all', 'block', 'preflight', 'validate-admission'])
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    request = {}
    try:
        request = json.load(__import__('sys').stdin)
        config = read_json(Path(args.config))
        inventory = request.get('turns', [request]) if args.action == 'check-all' else [request]
        for item in [repo for turn in inventory for repo in turn['repositories']]:
            require(not Path(args.config).resolve().is_relative_to(Path(item['path']).resolve()),
                    'policy must be outside agent repository')
        result = getattr(Engine(config), args.action.replace('-', '_'))(request)
    except (Blocked, OSError, KeyError, ValueError) as error:
        result = dict(version=VERSION, state='blocked', workspace=request.get('workspace'),
                      turn=request.get('turn'), repositories=request.get('repositories', []), reason=str(error) if isinstance(error, Blocked)
                      else 'preservation IO or contract failure')
    print(json.dumps(result, sort_keys=True))
    return 0 if ((args.action == 'preflight' and result.get('code') == 'git_ready')
                 or (args.action == 'validate-admission' and result.get('admission_validated') is True)
                 or (args.action == 'observe-finished' and result.get('observation_complete') is True)
                 or (result['state'] in ['verified', 'pending'] and args.action == 'begin')
                 or (result['state'] == 'pending' and result.get('publication_pending') is True)
                 or result['state'] == 'verified') else 2


if __name__ == '__main__':
    raise SystemExit(main())
