"""Retirement-only adapter, called solely by an explicitly reconciled resume."""
from pathlib import Path

import log_dedup as logs
from packed_admission import NormalPreparedRecovery
from packed_live import Adapter
from packed_plan import check_bindings
from packed_publication import PackedBatch, PinnedReaders
from packed_resume import retire_verified
from online_owner import LiveReaders
from scoped_fence import ClosedLogFence, WriterRoster
import reclaim


class ResumeAdapter(Adapter):
    def continue_retirement(self, group, journal, progress):
        readers, recovery, plan = self.readers, self.recovery, group['plan']
        if not isinstance(readers, LiveReaders) or not isinstance(recovery, NormalPreparedRecovery):
            raise logs.ArchiveError('Actual live-reader and normal recovery adapters required')
        if (Path(plan['source_root']) != readers.source
                or recovery.mapping['groups'].get(group['plan_sha256']) != group
                or logs.sha(reclaim.canonical(plan)) != group['plan_sha256']):
            raise logs.ArchiveError('Retirement differs from exact B-restored plan')
        for owner, database in group['databases'].items():
            name = 'protected5650' if owner == 'protected' else owner
            if not any(m['source'] == database for m in readers.config['readers'][name]['mounts']):
                raise logs.ArchiveError('Retirement database is outside actual serving mounts')
        def owners():
            self.check()
            for owner, database in group['databases'].items():
                check_bindings(database, group['source_rows'], owner)
        owners()
        pins = PinnedReaders([dict(pid=r['server_pid'], sha256=r['sha256'])
                              for r in readers.config['readers'].values()], owners)
        main = readers.config['readers']['main']
        writer = WriterRoster([dict(pid=main['server_pid'], sha256=main['sha256'])], owners)
        fence = ClosedLogFence(root=plan['source_root'], database=group['database'],
                               workspace_id=group['workspace_id'], plan=plan, roster=writer)
        batch = PackedBatch(plan, group['prepared'], journal, fence, pins, recovery,
                            reserve_bytes=self.reserve)
        result = retire_verified(batch, group, progress, reader_builds=len(self.probes))
        owners()
        return result
