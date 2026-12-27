"""Keep Vibe's existing checkout stable during an ordinary Dot send on Green.

The nightly path reconciler takes exclusive custody before changing an idle
checkout spelling. Hold the matching shared lock across preparation AND POST.
On a branch mismatch, the local binding service proves a completed transition
under exclusive custody before Vibe prepares the checkout and decides admission.
"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import urllib.error
import uuid

POOL = Path('/mnt/vk-storage/worktrees')
SERVING = Path('/home/mcp/code/worktrees')
CUSTODY = Path('/mnt/vk-storage/vk-archive-release-20261127/runtime/custody')
CONTROLLER = Path('/mnt/vk-storage/codexusage-capacity/runtime/controller/state.json')
# Read-only supplement for Green's existing ordinary-send contract.
SERVICE_DB = Path.home() / '.local/share/vibe-kanban-green-xdg/vibe-kanban/db.v2.sqlite'
DATABASE = SERVICE_DB.resolve()
PROC = Path('/proc')


class Hold(ValueError):
    """Only fixed, non-sensitive diagnostics may leave the connector."""


def require(condition, message):
    if not condition:
        raise Hold(message)


def read(api, path, expected=dict):
    response = api.http_get('/api/' + path)
    require(isinstance(response, dict) and response.get('success') is True
            and isinstance(response.get('data'), expected), 'Vibe returned an invalid preflight response')
    return response['data']


def identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise Hold('Workspace directory is missing; restore its registered checkout') from None
    require(not stat.S_ISLNK(info.st_mode),
            'Workspace directory is redirected; reconcile its registered branch and Git worktree')
    require(stat.S_ISDIR(info.st_mode), 'Workspace path is not a directory')
    return info.st_dev, info.st_ino


def check_lock(stream, root):
    info = os.fstat(stream.fileno())
    require(identity(CUSTODY) == root and CUSTODY.resolve(strict=True) == CUSTODY
            and not CUSTODY.stat().st_mode & 0o077 and CUSTODY.stat().st_uid == os.getuid()
            and stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and info.st_nlink == 1 and not info.st_mode & 0o077
            and os.path.samestat(info, Path(stream.name).lstat()), 'Workspace custody identity changed')


def open_existing(path):
    return open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK))


def git_reference(path):
    with open_existing(path) as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= 4096, 'Invalid worktree metadata')
        return stream.read(4097).decode().rstrip('\n')


def check_schedule():
    # Ordinary interactive admission would revoke scheduled grants. Do not
    # initiate it with a live grant or a goal eligible to acquire one.
    with open_existing(CONTROLLER) as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and not info.st_mode & 0o077, 'Capacity owner state unavailable')
        require(info.st_size <= 2**20, 'Capacity state exceeds the read limit')
        state = json.loads(stream.read(2**20 + 1))
    require(state['version'] == 2 and isinstance(state['goals'], dict)
            and all(g['eligible'] is False and g['grant'] is None for g in state['goals'].values()),
            'Scheduled capacity is active or eligible. Wait for an idle scheduling window')


def repository_directory(directory):
    """Accept a managed alias only with the caller's exact Git owner checks.

    Pin the alias inode, spelling and destination inode in both snapshots. The
    Git marker, common repository, registered backlink and expected HEAD below
    still have to agree. External or nested redirected targets remain held.
    """
    if not directory.is_symlink():
        return identity(directory)
    info = directory.lstat()
    target = directory.resolve(strict=True)
    require(target.is_relative_to(POOL) and target != POOL
            and target.parent.resolve(strict=True) == target.parent,
            'Repository alias leaves the managed worktree pool')
    return ('alias', info.st_dev, info.st_ino, str(directory.readlink()), str(target), identity(target))


class BranchMismatch(Hold):
    pass


def checkout(workspace, repos):
    # Mirror default_workspace_dir and git_branch_id. Refuse a rename, move,
    # missing checkout or legacy layout before invoking ensure_container_exists.
    label = workspace['name'] if workspace['name'] is not None else 'workspace'
    slug = re.sub('[^a-z0-9]+', '-', label.lower()).strip('-')[:16].rstrip('-')
    name = workspace['id'][:4] + '-' + slug
    physical, serving = POOL / name, SERVING / name
    require(workspace['archived'] is False and workspace['worktree_deleted'] is False
            and workspace['container_ref'] in (str(physical), str(serving))
            and SERVING.readlink() == POOL and POOL.resolve(strict=True) == POOL
            and serving.samefile(physical) and serving.resolve(strict=True) == physical
            and repos and workspace['branch'], 'Existing workspace alias could not be verified')
    binding = [identity(physical), workspace['branch'], workspace['name'], workspace['task_id']]
    for repo in sorted(repos, key=lambda r: r['id']):
        leaf = repo['name']
        require(leaf and leaf not in ('.', '..') and Path(leaf).name == leaf,
                'Invalid repository directory')
        directory = physical / leaf
        directory_id = repository_directory(directory)
        marker = directory / '.git'
        link = git_reference(marker)
        admin = Path(link.removeprefix('gitdir: '))
        require(link.startswith('gitdir: ') and admin.is_absolute()
                and admin.parent.samefile(Path(repo['path']) / '.git' / 'worktrees')
                and not admin.is_symlink()
                and Path(git_reference(admin / 'gitdir')).samefile(marker),
                'Git worktree owner changed')
        require(not any((admin / marker).exists() for marker in (
            'index.lock', 'HEAD.lock', 'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD',
            'rebase-merge', 'rebase-apply', 'sequencer', 'BISECT_START')),
            'Git is mid-operation. Finish the current merge, rebase or index update')
        if git_reference(admin / 'HEAD') != 'ref: refs/heads/' + workspace['branch']:
            raise BranchMismatch('Git branch or worktree owner changed')
        binding.append((repo['id'], leaf, directory_id, identity(admin)))
    editor = serving / repos[0]['name'] if len(repos) == 1 else serving
    return binding, str(serving), str(editor)


def quiescent(groups):
    """Match the writer's process-group check; a live or unreadable peer holds."""
    require(groups and all(type(g) is int and 0 < g < 2**32 for g in groups),
            'Native writer group evidence is missing')
    for process in PROC.iterdir():
        if not process.name.isdigit():
            continue
        try:
            raw = (process / 'stat').read_text()
        except FileNotFoundError:
            continue
        fields = raw.rsplit(') ', 1)[1].split()
        require(int(fields[2]) not in groups or fields[0] in ('Z', 'X'),
                'A previous native writer is still active')


def idle_snapshot(api, sid, wid):
    target = read(api, f'sessions/{sid}/provider-admission/target')
    require(DATABASE.is_file() and SERVICE_DB.samefile(DATABASE), 'Green database changed. Reload the verified connector release')
    require(target['running'] is False, 'A workspace turn is running. Wait for it to finish')
    require(target['workspace_id'] == wid and target['session_id'] == sid and target['executor'] == 'CODEX'
            and type(target['conflicting_jobs']) is bool
            and (target['status'] in ('ready', 'queued', 'checkpoint_required')
                 or (target['status'] == 'conflicting_jobs' and target['conflicting_jobs'])),
            'Workspace busy or ownership requires review')
    sessions = read(api, 'sessions?workspace_id=' + wid, list)
    ids = sorted(str(uuid.UUID(s['id'])) for s in sessions if s['workspace_id'] == wid)
    require(sid in ids and len(ids) == len(sessions), 'Session ownership changed')
    for other in ids:
        require(read(api, f'sessions/{other}/queue')['status'] == 'empty',
                'Workspace has queued work')
    custody = read(api, f'workspaces/{wid}/github-sync')
    checkpoint = target['status'] == 'checkpoint_required'
    require((target['blocker_code'] == 'native_terminal_capture_unverified' if checkpoint
             else target['blocker_code'] is None)
            and target.get('checkpoint_receipt') is None
            and target.get('available_checkpoint_receipt') is None,
            'Workspace requires an ownership or handoff checkpoint')
    require(not target['conflicting_jobs'] or target['status'] in ('queued', 'conflicting_jobs'),
            'Workspace has conflicting jobs')
    terminals = []
    if checkpoint or target['conflicting_jobs'] or custody['checkpoints']:
        from followup_boundary import ordinary_boundary
        terminals = ordinary_boundary(api, sid, wid, ids, target, custody)
    # Ordinary input does not consume old received records. A capacity queue
    # is different. Never submit into it or dismiss a retained input.
    inputs = sorted(str(uuid.UUID(i)) for i in custody['pending_input_ids'])
    require(custody['pending_queue_session_ids'] == [] and target['queue_pending'] is bool(inputs)
            and (target['status'] == 'queued') == bool(inputs), 'Workspace queue needs reconciliation')
    previous = target['predecessor_execution_id']
    require(previous is None or re.fullmatch('[0-9a-f]{64}', target['native_binding_sha256'] or ''),
            'Missing native session binding')
    return ids, inputs, previous, target['native_binding_sha256'], terminals


@contextmanager
def prepared(api, sid, config):
    """Callers submit at most once, inside the context, with the saved config."""
    if config['executor'] != 'CODEX':
        yield
        return
    entered = False
    try:
        session = read(api, 'sessions/' + sid)
        wid = str(uuid.UUID(session['workspace_id']))
        require(session['id'] == sid and session['executor'] == 'CODEX'
                and config['routing']['mode'] == 'shadow', 'Session selection changed')
        path = 'workspaces/' + wid
        root = identity(CUSTODY)
        # Protocol 1, read-only subset. Never create or replace a lock inode.
        with open_existing(CUSTODY / (wid + '.lock')) as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            check_lock(lock, root)
            check_schedule()
            before = idle_snapshot(api, sid, wid)
            workspace = read(api, path)
            require(workspace['id'] == wid, 'Workspace identity changed')
            repos = read(api, path + '/repos', list)
            try:
                binding, serving, editor = checkout(workspace, repos)
            except BranchMismatch:
                # No other failure can request a rebind. Release shared custody
                # before the resolver takes exclusive custody, then re-read all
                # scope and admission facts before touching the checkout.
                from followup_binding import request
                require(before[2] and not before[4], 'Checkout change requires an idle owner')
                fcntl.flock(lock, fcntl.LOCK_UN)
                request(wid, sid, before[2])
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                check_lock(lock, root)
                check_schedule()
                rebound = read(api, path)
                require(dict(rebound, branch=workspace['branch']) == workspace
                        and read(api, path + '/repos', list) == repos
                        and idle_snapshot(api, sid, wid) == before,
                        'Workspace changed during branch reconciliation')
                workspace = rebound
                binding, serving, editor = checkout(workspace, repos)
            alias = any(row[2][0] == 'alias' for row in binding[4:])
            if alias:
                from followup_binding import check_alias_owner
                check_alias_owner(workspace, repos, before[4])
            prepared_editor = editor
            if workspace['container_ref'] != serving or alias:
                prepared_editor = read(api, path + '/integration/editor/path')['workspace_path']
            current = read(api, path)
            # Legacy writers replace the physical registration with the serving
            # alias. New writers keep the original physical workspace. Prove
            # both the registration and the exact editor leaf before dispatch.
            ref = current['container_ref']
            require(current['id'] == wid and ref in (workspace['container_ref'], serving)
                    and checkout(current, read(api, path + '/repos', list))[0] == binding,
                    'Checkout changed during preparation')
            require(prepared_editor == str(Path(ref) / Path(editor).relative_to(serving)),
                    'Unexpected prepared checkout')
            require(api.resolve_followup_config(sid) == config, 'Saved selection changed')
            require(idle_snapshot(api, sid, wid) == before, 'Session or pending input changed')
            if alias:
                check_alias_owner(current, repos, before[4])
            check_schedule()
            check_lock(lock, root)
            entered = True
            yield
    except Exception as exc:
        if entered:
            raise
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
            reason = f'Vibe checkout preflight returned HTTP {exc.code}'
        elif isinstance(exc, Hold):
            reason = str(exc)
        elif isinstance(exc, BlockingIOError):
            reason = 'Workspace is under exclusive archive custody'
        else:
            reason = 'Workspace checkout, custody or capacity state unavailable'
        raise Hold(reason + '. No follow-up sent.') from None
