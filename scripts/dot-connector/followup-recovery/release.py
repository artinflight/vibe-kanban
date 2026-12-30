"""Plan, install or verify the Green connector overlay from a clean Git commit.

Keep the backend, adapter, credentials, live data and saved requests out of the
release payload. Service activation is a separate, idle-only operation.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
SSD = Path('/mnt/vk-storage')
LIVE = Path.home() / 'code/vibe-dot-connector'
UNITS = Path.home() / '.config/systemd/user'
DATABASE = Path.home() / '.local/share/vibe-kanban-green-xdg/vibe-kanban/db.v2.sqlite'
CALLERS = {
    'adapter.py': '4b630485d65206897b8ed8419a16a9151be6ed17b8b825d6b00094a30428382c',
    'codex_selection.py': '6dfae5fa5e1673a8fc65fc4f841c14e914d95c6e35634f858ab827957e19605d',
}

DOT = 'dot_followup_dispatch.py'
DOT_ORIGINAL = '847ed834dab0de23496441d36933cc6f45398cc8d8c15a8b11dae9a49c31c9ad'
DOT_GUARDED = '86f6fea9225f533e70eed207635fa41bcf7ce7425d9493eecb1f637b23aeb096'
MODULES = ('followup_boundary.py', 'followup_binding.py', 'followup_checkout.py', 'followup_dispatch.py')
SERVICES = ('vk-followup-observer.socket', 'vk-followup-observer@.service',
            'vk-followup-binding.service')


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(files):
    return sha(json.dumps({path.name: sha(data) for path, data in files.items()},
                          sort_keys=True).encode())


def guarded_dispatch(source):
    """Patch only the reviewed private variant, retaining routing and WakeWatch receipts."""
    if sha(source) == DOT_GUARDED:
        return source
    require(sha(source) == DOT_ORIGINAL, 'Review the changed Dot dispatch contract')
    anchor = b"    try:\n        queue = api.http_get(f'/api/sessions/{sid}/queue')"
    guard = b'    from followup_dispatch import reject_delivery_probe\n    reject_delivery_probe(prompt)\n'
    result = source.replace(anchor, guard + anchor)
    require(sha(result) == DOT_GUARDED, 'Unexpected Dot dispatch transformation')
    return result


def payload(folder):
    require(re.fullmatch(r'/mnt/vk-storage/[-a-zA-Z0-9_./]+', str(folder))
            and folder.resolve(strict=True) == folder and SSD.is_mount()
            and folder.stat().st_uid == os.getuid() and not folder.stat().st_mode & 0o077,
            'Expected a private mounted Green data directory')
    result = {LIVE / n: (ROOT / n).read_bytes() for n in MODULES}
    result[LIVE / DOT] = guarded_dispatch((LIVE / DOT).read_bytes())
    for name in SERVICES:
        if name.endswith('binding.service'):
            template = (ROOT / (name + '.in')).read_text()
            require(template.count('@GREEN_DATABASE_DIRECTORY@') == 1, 'Invalid unit template')
            result[UNITS / name] = template.replace('@GREEN_DATABASE_DIRECTORY@', str(folder)).encode()
        else:
            result[UNITS / name] = (ROOT / name).read_bytes()
    return result


def installed(paths):
    require(all(sha((LIVE / name).read_bytes()) == pin for name, pin in CALLERS.items()),
            'Adapter changed. Revalidate the dispatch and receipt contracts before installing')
    for path in paths:
        require(path.is_file() and not path.is_symlink() and path.stat().st_uid == os.getuid()
                and path.stat().st_nlink == 1 and not path.stat().st_mode & 0o022,
                'Expected the existing owner-controlled Green overlay')
    files = {p: p.read_bytes() for p in paths}
    if LIVE / DOT in files:
        guarded_dispatch(files[LIVE / DOT])
    return files


def install(desired, before, expected, backup):
    require(fingerprint(before) == expected and installed(desired) == before,
            'Installed overlay changed. Review a fresh plan')
    backup.mkdir(mode=0o700, parents=False, exist_ok=False)
    for path, data in before.items():
        saved = backup / path.name
        saved.write_bytes(data)
        require(saved.read_bytes() == data, 'Rollback verification failed')
    staged = {}
    try:
        for path, data in desired.items():
            if data == before[path]:
                continue
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
                staged[path] = Path(out.name)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
        require(installed(desired) == before, 'Concurrent deploy detected')
        for path, stage in staged.items():
            os.replace(stage, path)
        require(installed(desired) == desired, 'Installed verification failed')
    finally:
        for stage in staged.values():
            stage.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['plan', 'install', 'verify'])
    parser.add_argument('--expect')
    args = parser.parse_args()
    os.umask(0o077)
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=ROOT, text=True).strip()
    git('ls-files', '--error-unmatch', *MODULES, 'release.py', SERVICES[0], SERVICES[1],
        SERVICES[2] + '.in')
    require(not git('status', '--porcelain', '--', '.'), 'Commit and review overlay sources first')
    revision = git('rev-parse', 'HEAD')
    desired = payload(DATABASE.resolve(strict=True).parent)
    before = installed(desired)
    report = dict(revision=revision, current=fingerprint(before), candidate=fingerprint(desired),
                  changed=[p.name for p in desired if desired[p] != before[p]])
    if args.action == 'install' and desired != before:
        backup = SSD / ('vk-followup-rollback-' + revision[:12] + '-' + fingerprint(before)[:12])
        install(desired, before, args.expect, backup)
        report.update(installed=fingerprint(installed(desired)), activation='pending')
        (backup / 'release.json').write_text(json.dumps(report))
    print(json.dumps(report, sort_keys=True))
    if args.action == 'verify':
        require(before == desired, 'Installation differs from the selected release')


if __name__ == '__main__':
    main()