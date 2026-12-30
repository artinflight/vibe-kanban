from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import release


class Overlay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.addCleanup(patch.stopall)
        patch.object(release, 'LIVE', self.tmp).start()
        patch.object(release, 'CALLERS', {'adapter.py': release.sha(b'adapter')}).start()
        (self.tmp / 'adapter.py').write_bytes(b'adapter')
        self.file = self.tmp / 'followup_checkout.py'
        self.file.write_bytes(b'reviewed')
        self.file.chmod(0o600)
        self.old = {self.file: b'reviewed'}
        self.new = {self.file: b'next'}
        self.backup = self.tmp / 'rollback'

    def test_only_planned_revision_can_be_replaced(self):
        with self.assertRaises(SystemExit):
            release.install(self.new, self.old, 'stale', self.backup)
        self.assertFalse(self.backup.exists())
        self.assertEqual(self.file.read_bytes(), b'reviewed')
        release.install(self.new, self.old, release.fingerprint(self.old), self.backup)
        self.assertEqual(release.installed(self.new), self.new)
        self.assertEqual((self.backup / self.file.name).read_bytes(), b'reviewed')

    def test_only_pinned_dispatch_can_gain_guard_once(self):
        source = b"    try:\n        queue = api.http_get(f'/api/sessions/{sid}/queue')"
        expected = (b"    from followup_dispatch import reject_delivery_probe\n"
                    b"    reject_delivery_probe(prompt)\n" + source)
        with patch.object(release, 'DOT_ORIGINAL', release.sha(source)), \
                patch.object(release, 'DOT_GUARDED', release.sha(expected)):
            self.assertEqual(release.guarded_dispatch(source), expected)
            self.assertEqual(release.guarded_dispatch(expected), expected)
            with self.assertRaises(SystemExit):
                release.guarded_dispatch(source + b'changed')

    def test_changed_adapter_and_competing_owner_hold(self):
        self.file.write_bytes(b'competing')
        with self.assertRaises(SystemExit):
            release.install(self.new, self.old, release.fingerprint(self.old), self.backup)
        self.assertEqual(self.file.read_bytes(), b'competing')
        (self.tmp / 'adapter.py').write_bytes(b'other')
        with self.assertRaises(SystemExit):
            release.installed(self.new)
