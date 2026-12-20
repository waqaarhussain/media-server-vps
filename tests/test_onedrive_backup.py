import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import onedrive_backup as cloud


OLD = 'media-server-20261122T013524243994Z.tar.gz.gpg'
NEW = 'media-server-20261220T000000123456Z.tar.gz.gpg'


class OneDriveRestoreTests(unittest.TestCase):
    def download(self, *, managed=False, committed=False, corrupt=False):
        remote = 'media_onedrive:Documents/Backups/Media Server'
        daily = remote + '/' + cloud.MANAGED
        payload = b'encrypted archive'

        def rclone(config, operation, target, *args):
            if operation == 'lsjson':
                if args == ('--dirs-only',):
                    return json.dumps([{'Name': cloud.MANAGED}] if managed else [])
                names = [NEW] if target == daily else [OLD]
                if target == daily and committed:
                    names.append(NEW + '.sha256')
                return json.dumps([{'Name': name, 'Size': 10} for name in names])
            if operation == 'copyto':
                args[0].write_bytes(payload)
            elif operation == 'cat':
                return hashlib.sha256(b'bad' if corrupt else payload).hexdigest()
            else:
                self.fail(operation)

        with tempfile.TemporaryDirectory() as temp, patch.object(cloud, 'rc', side_effect=rclone), \
                patch('builtins.input', return_value=''):
            return cloud.download(Path(temp) / 'rclone.conf', remote, Path(temp)).name

    def test_existing_archive_bootstraps_an_empty_daily_folder(self):
        self.assertEqual(self.download(), OLD)

    def test_uncommitted_daily_upload_is_ignored(self):
        self.assertEqual(self.download(managed=True), OLD)

    def test_newest_committed_archive_is_default(self):
        self.assertEqual(self.download(managed=True, committed=True), NEW)

    def test_checksum_mismatch_blocks_restore(self):
        with self.assertRaisesRegex(ValueError, 'failed its checksum'):
            self.download(managed=True, committed=True, corrupt=True)

    def test_timer_is_configured_after_restore_and_reuses_original_passphrase(self):
        order = []

        def install(args, *, restore_secret):
            self.assertEqual(args.restore, Path('/test/archive'))
            self.assertEqual(restore_secret, b'original passphrase\n')
            order.append('installed')

        with patch.object(cloud, 'connect', return_value='media_onedrive:'), \
                patch.object(cloud, 'download', return_value=Path('/test/archive')), \
                patch.object(cloud.manage, 'passphrase', return_value=b'original passphrase\n'), \
                patch.object(cloud, 'configure', side_effect=lambda *args: order.append('scheduled')):
            from types import SimpleNamespace
            cloud.restore(SimpleNamespace(), install)
        self.assertEqual(order, ['installed', 'scheduled'])
