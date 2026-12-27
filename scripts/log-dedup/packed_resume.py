"""Explicit, pinned recovery of interrupted publication or journaled retirement.

No automatic retry: caller proves dead prior controller and binds actual recovery
and unchanged live readers. Completed batches are verified, never reconverted.
"""
import json
import re
from pathlib import Path
import subprocess
import time

import log_dedup as logs
from packed_admission import pinned
from packed_controller import existing_owner, selection
from packed_publication import PackedBatch, directory, stable
from types import SimpleNamespace
from packed_recovery import write_new
import reclaim


def read_unit(name):
    """Retry only a disconnected read-only query; never retry an action."""
    args = ['systemctl', '--user', 'show', name, '-p', 'MainPID',
            '-p', 'InvocationID', '-p', 'ActiveState', '-p', 'FreezerState', '-p', 'ControlGroup']
    for attempt in range(3):
        result = subprocess.run(args, capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            return dict(line.split('=', 1) for line in result.stdout.splitlines())
        if (attempt == 2 or result.stderr.strip() !=
                'Failed to get properties: Transport endpoint is not connected'):
            raise subprocess.CalledProcessError(result.returncode, args, result.stdout, result.stderr)
        time.sleep(1)


def journal_pins(folder):
    return [dict(path=str(p), sha256=reclaim.file_hash(p))
            for p in sorted(Path(folder).rglob('*.json'))]


def verified_eof(group, journal, reader_builds=None):
    """Reuse full-EOF evidence only for the exact unchanged published inodes."""
    journal = Path(journal)
    proof = json.loads((journal/'READER_EOF.json').read_bytes())
    sealed = json.loads((journal/'PLAN.json').read_bytes())
    root = Path(group['plan']['source_root'])
    expected = {str(root/r['path']) for r in group['plan']['files']}
    if (proof['plan_sha256'] != group['plan_sha256'] or proof['full_EOF_verified'] is not True
            or proof['files'] != len(expected) or set(proof['versions']) != expected
            or proof['raw_bytes'] != sum(r['raw_bytes'] for r in group['plan']['files'])
            or reader_builds is not None and proof['production_reader_builds'] != reader_builds):
        raise ValueError('Exact qualified full-EOF evidence required')
    for row in sealed['files']:
        path = root/row['path']
        if (logs.version(logs.regular(path)) != proof['versions'][str(path)]
                or reclaim.file_hash(path) != row['packed_sha256']
                or {k:v for k,v in reclaim.metadata_for(path).items() if k != 'atime_ns'}
                   != {k:v for k,v in row['metadata'].items() if k != 'atime_ns'}):
            raise ValueError('Published history changed after verified EOF')
    return proof


def retire_verified(batch, group, checkpoint, reader_builds=None):
    """Finish the existing unlink intent; never republish or rewrite EOF proof."""
    with batch.fence.held():
        batch.guard()
        verified_eof(group, batch.journal, reader_builds)
        return batch.retire(checkpoint)


def inspect_partial(group, journal):
    journal = Path(journal)
    if not (journal/'PLAN.json').exists():
        # The normal publisher creates this directory before reading/sealing
        # originals. An empty journal is resumable only with untouched sources
        # and no retained staging; absence of PLAN alone is not proof.
        directory(journal)
        if any(journal.iterdir()):
            raise ValueError('Unsealed journal contains unrecorded files')
        root = Path(group['plan']['source_root'])
        parent = logs.safe_path(root, group['plan']['files'][0]['path']).parent
        retained = parent/('.log-retained-'+group['plan_sha256'])
        if retained.exists() or retained.is_symlink():
            raise ValueError('Unsealed batch has retained staging; preserve and review')
        for row in group['plan']['files']:
            source = logs.safe_path(root, row['path'])
            st = logs.regular(source)
            if logs.version(st) != row['identity'] or st.st_nlink != 1:
                raise ValueError('Unsealed source changed before publication')
        return dict(stage='prepublication', files=len(group['plan']['files']))
    sealed = json.loads((journal/'PLAN.json').read_bytes())
    if (sealed['plan_sha256'] != group['plan_sha256']
            or sealed['prepared'] != group['prepared']
            or [r['path'] for r in sealed['files']] != [r['path'] for r in group['plan']['files']]):
        raise ValueError('Partial plan differs')
    root = Path(group['plan']['source_root'])
    parent = (root/sealed['files'][0]['path']).parent
    retained = parent/('.log-retained-'+group['plan_sha256'])
    allowed_journal, allowed_retained = {'PLAN.json'}, set()
    retiring = (journal/'RETIREMENT.json').exists()
    if retiring:
        allowed_journal.update({'PUBLISHED.json', 'READER_EOF.json', 'RETIREMENT.json'})
        published = json.loads((journal/'PUBLISHED.json').read_bytes())
        if (published['plan_sha256'] != group['plan_sha256']
                or published['published'] != len(sealed['files']) or not published['originals_retained']):
            raise ValueError('Exact completed publication required')
        verified_eof(group, journal)
    for name, row in sealed['packs'].items():
        for path in [parent/'.log-packs'/name, Path(group['prepared'])/'.log-packs'/name]:
            if logs.regular(path).st_size != row['bytes'] or reclaim.file_hash(path) != row['sha256']:
                raise ValueError('Published or prepared pack changed')
    def checked(path, identity, digest, links):
        st = logs.regular(path)
        if stable(st) != identity or st.st_nlink not in links or reclaim.file_hash(path) != digest:
            raise ValueError('Partial original or replacement changed')
    for number, row in enumerate(sealed['files']):
        source = root/row['path']
        old, new = retained/(source.name+'.old'), retained/(source.name+'.new')
        state_path = journal/f'ENTRY-{number:03d}.json'
        state = json.loads(state_path.read_bytes()) if state_path.exists() else None
        if state is not None:
            allowed_journal.add(state_path.name)
            if state['source'] != row['path']:
                raise ValueError('Partial entry belongs to another source')
        if state and stable(logs.regular(source)) == state['new']:
            checked(source, state['new'], row['packed_sha256'], [1])
            checked(old, row['original'], row['original_sha256'], [1])
            if new.exists():
                raise ValueError('Unexpected published staging file')
        else:
            if retiring:
                raise ValueError('Retirement requires every published replacement')
            checked(source, row['original'], row['original_sha256'], [2] if old.exists() else [1])
            if old.exists():
                checked(old, row['original'], row['original_sha256'], [2])
            if state:
                if not old.exists():
                    raise ValueError('Staged replacement lacks retained original')
                checked(new, state['new'], row['packed_sha256'], [1])
            elif new.exists():
                raise ValueError('Unrecorded staging needs separate review')
        for path in [old, new]:
            if path.exists():
                allowed_retained.add(path.name)
    if ({p.name for p in journal.iterdir()} != allowed_journal
            or {p.name for p in retained.iterdir()} != allowed_retained):
        raise ValueError('Unsupported partial state or foreign retained files')
    if retiring:
        intent = json.loads((journal/'RETIREMENT.json').read_bytes())
        if intent['plan_sha256'] != group['plan_sha256']:
            raise ValueError('Foreign retirement intent')
        expected_objects = set()
        for row in sealed['files']:
            old = retained/(Path(row['path']).name+'.old')
            with old.open('rb') as stream:
                head = stream.read(len(logs.MAGIC))
            if head == logs.MAGIC:
                expected_objects.update(c['sha256'] for c in logs.load_manifest(old)['chunks'])
        if set(intent['objects']) != expected_objects:
            raise ValueError('Retirement intent differs from retained originals')
        referenced = PackedBatch.remaining_loose_references(SimpleNamespace(parent=parent, retained=retained))
        missing = 0
        directory(parent/'.log-objects')
        for key, row in intent['objects'].items():
            if not re.fullmatch('[0-9a-f]{64}', key):
                raise ValueError('Exact object digest required')
            path = parent/'.log-objects'/(key+'.gz')
            if not path.exists() and not path.is_symlink():
                if key in referenced:
                    raise ValueError('Missing object is still referenced by another history')
                missing += 1
            else:
                checked(path, row['identity'], row['sha256'], [1])
        return dict(stage='retirement', objects_already_removed=missing, objects_in_intent=len(expected_objects))
    return dict(stage='publication')


def inspect(mapping_reference, folder, adapter, *, failure_reference=None, progress=None):
    """Read every receipt and current source without publishing or retiring."""
    folder = Path(folder)
    mapping = pinned(mapping_reference)
    keys, names = selection(mapping)
    run = json.loads((folder/'RUN.json').read_bytes())
    original_failure = json.loads((folder/'FAILURE.json').read_bytes())
    failure = pinned(failure_reference) if failure_reference else original_failure
    if (run['mapping'] != mapping_reference or run['groups'] != keys
            or run['source_files'] != len(names) or original_failure['total'] != len(keys)
            or (folder/'RESULT.json').exists() or (folder/'SUMMARY.json').exists()):
        raise ValueError('Exact interrupted run before sealing required')
    completed = failure['completed']
    if type(completed) is not int or not original_failure['completed'] <= completed < len(keys):
        raise ValueError('Exact interrupted batch required')
    expected_top = {'RUN.json', 'FAILURE.json'}
    for number in range(completed + 1):
        expected_top.update({f'INTENT-{number:04d}.json', f'batch-{number:04d}'})
        if number < completed:
            expected_top.add(f'BATCH-{number:04d}.json')
    if {p.name for p in folder.iterdir()} != expected_top:
        raise ValueError('Unexpected, missing or uncertain transaction receipts')
    adapter.check()
    for number, key in enumerate(keys):
        group = mapping['groups'][key]
        journal = folder/f'batch-{number:04d}'
        if number <= completed:
            intent = json.loads((folder/f'INTENT-{number:04d}.json').read_bytes())
            if intent != dict(plan_sha256=key, journal=str(journal), replay_allowed=False):
                raise ValueError('Transaction intent differs')
        if number < completed:
            receipt = json.loads((folder/f'BATCH-{number:04d}.json').read_bytes())
            proof = adapter.verify(group, journal)
            retired = json.loads((journal/'RETIRED.json').read_bytes())
            if (receipt != dict(plan_sha256=key, retirement=retired,
                                verification=proof, journal=str(journal))
                    or not retired['originals_released'] or not proof['full_EOF_verified']
                    or proof['files'] != len(group['files'])):
                raise ValueError('Completed receipt no longer matches current history')
            if progress is not None and ((number + 1) % 16 == 0 or number + 1 == completed):
                progress(dict(phase='completed_batches_reconciled', completed=completed,
                              total=len(keys), audited_batches=number + 1))
        elif number == completed:
            partial = inspect_partial(group, journal)
        else:
            for row in group['plan']['files']:
                path = logs.safe_path(Path(mapping['source_root']), row['path'])
                if logs.version(logs.regular(path)) != row['identity']:
                    raise ValueError('Unstarted source changed')
    adapter.check()
    return dict(mapping=mapping_reference, completed=completed, total=len(keys),
                source_files=len(names), journals=journal_pins(folder),
                partial=partial, failure_reference=failure_reference)


def resume(mapping_reference, folder, owner_lock, adapter, review_reference,
           attempt_folder, *, maximum_seconds, checkpoint=lambda value: None):
    if type(maximum_seconds) is not int or not 1 <= maximum_seconds <= 21600:
        raise ValueError('Bounded duration required')
    folder, attempt_folder = Path(folder), Path(attempt_folder)
    review = pinned(review_reference)
    with existing_owner(owner_lock) as owner_check:
        if inspect(mapping_reference, folder, adapter, failure_reference=review.get('failure_reference'),
                   progress=checkpoint) != review:
            raise ValueError('Reviewed state changed; preserve and inspect again')
        write_new(attempt_folder/'RESUME_INTENT.json', dict(review=review_reference,
                  original_run=str(folder), replay_allowed=False))
        mapping = pinned(mapping_reference)
        keys, names = selection(mapping)
        began, completed = time.monotonic(), review['completed']
        def guard():
            owner_check(); adapter.check()
            if time.monotonic()-began > maximum_seconds:
                raise TimeoutError('Reviewed recovery deadline exceeded')
        try:
            for number in range(completed, len(keys)):
                guard()
                key = keys[number]; group = mapping['groups'][key]
                journal = folder/f'batch-{number:04d}'
                if number != review['completed']:
                    write_new(folder/f'INTENT-{number:04d}.json',
                              dict(plan_sha256=key, journal=str(journal), replay_allowed=False))
                def progress(phase, path):
                    owner_check()
                    if time.monotonic()-began > maximum_seconds:
                        raise TimeoutError('Reviewed recovery deadline exceeded')
                    checkpoint(dict(phase=phase, path=str(path), batch=number,
                                    completed=completed, total=len(keys)))
                if number == review['completed'] and review['partial']['stage'] == 'retirement':
                    outcome = adapter.continue_retirement(group, journal, progress)
                else:
                    outcome = adapter.convert(group, journal, progress)
                guard()
                proof = adapter.verify(group, journal)
                if (outcome.get('plan_sha256') != key or not outcome.get('originals_released')
                        or proof.get('plan_sha256') != key or proof.get('files') != len(group['files'])
                        or proof.get('full_EOF_verified') is not True):
                    raise ValueError('Complete retirement and current full EOF required')
                write_new(folder/f'BATCH-{number:04d}.json', dict(plan_sha256=key,
                          retirement=outcome, verification=proof, journal=str(journal)))
                completed += 1
                checkpoint(dict(phase='batch_committed', completed=completed, total=len(keys)))
            guard()
            summary = dict(complete=True, source_files=len(names), groups=len(keys),
                           mapping=mapping_reference, elapsed_seconds=time.monotonic()-began,
                           recovered_from=review_reference)
            write_new(folder/'SUMMARY.json', summary)
            proof = adapter.seal(sorted(folder.rglob('*.json')))
            if proof.get('independent_recovery_verified') is not True:
                raise ValueError('Restored journal closure required')
            guard()
            result = dict(summary, recovery=proof)
            write_new(folder/'RESULT.json', result)
            return result
        except BaseException as error:
            write_new(attempt_folder/'RESUME_FAILURE.json', dict(completed=completed,
                      error_type=type(error).__name__, reason=str(error)[:1000],
                      replay_allowed=False, preserve_every_journal=True))
            raise
