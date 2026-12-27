"""Admit a recovered finite conversion without deleting failed-attempt evidence."""
import hashlib
import json
import re
from pathlib import Path

from packed_admission import pinned
from packed_recovery import verify_scope


def file_reference(path):
    path = Path(path)
    return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def verify_journal_recovery(folder, recovery_folder, closure, *, forward_batch=False):
    folder, recovery_folder = Path(folder), Path(recovery_folder)
    def included(path):
        if not forward_batch:
            return path != folder/'RESULT.json'
        # Only these receipts are written after the forward batch seals inputs.
        # Preparation, mapping, recovery and publication records stay required.
        return not (path.parent == folder and (
            path.name == 'RESULT.private.json' or re.fullmatch(
                r'(RUN_JOURNAL_[0-9]{4}|BATCH_RESULT)_(INTENT|CAPTURE|VERIFIED)\.private\.json',
                path.name)))
    expected = {str(p) for p in folder.rglob('*.json') if included(p)}
    restored_paths, checkpoints = set(), []
    captures = sorted(recovery_folder.glob('RUN_JOURNAL_*_CAPTURE.private.json'))
    for capture_path in captures:
        prefix = str(capture_path).removesuffix('_CAPTURE.private.json')
        rows = json.loads(Path(prefix+'_INTENT.private.json').read_bytes())['files']
        capture = json.loads(capture_path.read_bytes())
        verified = json.loads(Path(prefix+'_VERIFIED.private.json').read_bytes())
        if verified['checkpoint'] != capture:
            raise ValueError('Restoration belongs to another checkpoint')
        verify_scope(capture, rows)
        proof = verified['actual_independent_normal_restore']
        flags = ('independent_owner_controls_restore_verified',
                 'normal_leased_consumer_entrypoint_verified',
                 'actual_existing_B_backed_consumer_route_verified')
        if (any(proof.get(k) is not True for k in flags)
                or proof['manifest_sha256'] != capture['manifest_sha256']
                or proof['files'] != len(rows)
                or proof['raw_bytes'] != sum(r['bytes'] for r in rows)):
            raise ValueError('Actual independent journal restoration required')
        wanted = {r['path']: (r['bytes'], r['sha256']) for r in rows}
        actual = proof['actual_normal_reader_restore']
        if ({r['source']: (r['bytes'], r['sha256']) for r in actual} != wanted
                or len(actual) != len(rows)
                or any(r.get('Linux_metadata_verified') is not True for r in actual)):
            raise ValueError('Restored journal content or metadata differs')
        for row in rows:
            path = Path(row['path'])
            if (str(path) not in expected or str(path) in restored_paths
                    or path.stat().st_size != row['bytes']
                    or file_reference(path)['sha256'] != row['sha256']):
                raise ValueError('Current journal scope/content differs from restoration')
            restored_paths.add(str(path))
        checkpoints.append(dict(index_reference=capture['index_reference'],
                                manifest_sha256=capture['manifest_sha256']))
    if (restored_paths != expected or not expected
            or closure['independent_recovery_verified'] is not True
            or closure['files'] != len(expected) or closure['checkpoints'] != checkpoints):
        raise ValueError('Incomplete or unexpected journal recovery coverage')
    return dict(files=len(expected), checkpoints=len(checkpoints),
                actual_independent_normal_restore_verified=True)


def admit_recovered_completion(reference, root, *, operation, groups, files):
    """Recheck pinned acceptance and preserved receipts; this performs no action."""
    root = Path(root)
    accepted = pinned(reference)
    if (accepted['format'] != 'vk-packed-finite-reconciled-v1'
            or accepted['operation'] != operation or accepted['groups'] != groups
            or accepted['source_files'] != files
            or accepted['current_EOF_SQL_readers_verified'] is not True
            or accepted['journal_recovery']['actual_independent_normal_restore_verified'] is not True
            or accepted['publication_result']['path'] != str(root/'RESULT.private.json')):
        raise ValueError('Exact finite recovered acceptance required')
    result = pinned(accepted['publication_result'])
    successful = pinned(accepted['successful_attempt_result'])
    if (result != successful or result['operation'] != operation
            or result['complete'] is not True or result['groups'] != groups
            or result['source_files'] != files
            or result['actual_paired_readers'] is not True
            or result['recovery']['independent_recovery_verified'] is not True):
        raise ValueError('Successful recovery result differs')
    batches = accepted['batch_receipts']
    expected = {str(root/'publication/transactions'/f'BATCH-{n:04d}.json') for n in range(groups)}
    if len(batches) != groups or {r['path'] for r in batches} != expected:
        raise ValueError('Every completed batch must be pinned')
    failures = accepted['preserved_failures']
    if str(root/'FAILURE.private.json') not in {r['path'] for r in failures}:
        raise ValueError('Original failure must remain explicitly preserved')
    for row in batches + failures:
        if file_reference(row['path']) != row:
            raise ValueError('Completed or failed receipt changed')
    return result
