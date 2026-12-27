"""One scheduled qualification of the existing daily service; never retry a launch."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def require_unstarted(state, expected_invocation):
    if (state['MainPID'] != '0' or state['ActiveState'] not in ('inactive', 'failed')
            or state['InvocationID'] != expected_invocation or state['ControlGroup']):
        raise ValueError('Daily service changed; reconcile instead of launching')


def launch_once(folder, command, write_new, invoke=subprocess.run):
    write_new(folder/'DAILY_START_INTENT.private.json',
              dict(at=time.time(), command=command, replay_allowed=False))
    result = invoke(command, capture_output=True, text=True, timeout=15660)
    write_new(folder/'DAILY_START_RETURN.private.json',
              dict(at=time.time(), returncode=result.returncode,
                   stdout=result.stdout[-2000:], stderr=result.stderr[-2000:]))
    result.check_returncode()


def main():
    folder = Path(__file__).resolve().parent
    config_path = folder/'CONFIG.private.json'
    c = json.loads(config_path.read_bytes())
    sys.path.insert(0, c['installed_source'])
    from incremental import source, digest
    from packed_recovery import write_new
    from packed_admission import pinned
    import automatic
    for row in c['sources']:
        source(row)
    began = time.time()
    if not began < c['not_before'] < c['deadline'] or c['deadline'] - began > 28800:
        raise ValueError('Bounded future qualification window required')
    write_new(folder/'STARTED.private.json', dict(at=began, pid=os.getpid(),
              invocation=os.environ['INVOCATION_ID'], config_sha256=digest(config_path)))
    write_new(folder/'PROGRESS.private.json', dict(at=began, completed=0, total=1,
              phase='waiting_for_saved_daytime_window', not_before=c['not_before']))
    try:
        # A bounded script sleeps; no model, polling or progress credit is used.
        time.sleep(max(0, c['not_before']-time.time()))
        if not automatic.allowed_window(time.time()) or time.time()+15600 > c['deadline']:
            raise ValueError('Saved daytime window or finite deadline unavailable')
        ready = json.loads((folder/'READY.private.json').read_bytes())
        plan = pinned(ready['plan']); cfg = pinned(plan['self_config'])
        proof = pinned(ready['control_recovery'])
        if not proof['complete'] or not proof['actual_normal_B']:
            raise ValueError('Independent control restoration required')
        for row in cfg['sources']:
            source(row)
        status = dict(line.split('=',1) for line in subprocess.check_output(
            ['systemctl','--user','show',c['daily_unit'],'-p','MainPID',
             '-p','InvocationID','-p','ActiveState','-p','ControlGroup'],
            text=True, timeout=10).splitlines())
        require_unstarted(status, c['prior_daily_invocation'])
        root = Path(c['state_root'])
        if any((root/name).exists() for name in ['ACTIVE.private.json','AUTOMATIC_HOLD.private.json']):
            raise ValueError('Existing conversion custody or failure requires review')
        launch_once(folder, ['systemctl','--user','start','--wait',c['daily_unit']], write_new)
        enabled_path = Path(c['activation_folder'])/'ENABLED.private.json'
        enabled = json.loads(enabled_path.read_bytes())
        if (not enabled['complete'] or enabled['at'] < c['not_before']
                or enabled['nightly_commissioned'] is not False):
            raise ValueError('Exact forward qualification and timer acceptance required')
        write_new(folder/'RESULT.private.json', dict(at=time.time(), complete=True,
                  forward_qualified=True, operation=c['operation'], nightly_commissioned=False,
                  full_dedup_complete=False, enabled=dict(path=str(enabled_path), sha256=digest(enabled_path))))
        # Completion is the only verified progress after the scheduled wait.
        temporary=folder/'PROGRESS.complete.tmp'
        write_new(temporary,dict(at=time.time(), completed=1, total=1,phase='forward_qualification_complete'))
        os.replace(temporary,folder/'PROGRESS.private.json')
    except BaseException as error:
        write_new(folder/'FAILURE.private.json',dict(at=time.time(),error_type=type(error).__name__,
                  reason=str(error)[:1000],preserve_all_receipts=True,replay_allowed=False))
        raise


if __name__ == '__main__':
    main()
