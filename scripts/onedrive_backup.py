"""Restore and schedule encrypted media server backups on personal OneDrive."""
import base64
import configparser
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import getpass
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit
from urllib.request import Request

import manage

ROOT = Path('/var/lib/media-server-onedrive')
CONFIG = ROOT / 'rclone.conf'
SECRET = ROOT / 'backup-passphrase'
TARGET = ROOT / 'target'
DEFAULT_FOLDER = 'Documents/Backups/Media Server'
CONNECT = 'https://raw.githubusercontent.com/waqaarhussain/media-server-vps/main/scripts/onedrive-connect.ps1'
MANAGED = 'media-server-daily-v1'
ARCHIVE = re.compile(r'media-server-(\d{8}T\d{12}Z)\.tar\.gz\.gpg')
SERVICE = 'media-server-onedrive.service'
TIMER = 'media-server-onedrive.timer'
UNITS = Path('/etc/systemd/system')
KEEP_CLOUD = 30
KEEP_LOCAL = 2


def command(args, *, timeout=3600):
    try:
        return subprocess.run(list(map(str, args)), check=True, capture_output=True,
                              text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError('A OneDrive or system command failed. Check the connection and try again.') from None


def rc(config, *args):
    return command(['rclone', '--config', config, '--log-level', 'ERROR', *args])


def prepare_directory(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def graph(token, path):
    # Never follow a redirect carrying the bearer token to another host.
    from urllib.request import HTTPRedirectHandler, build_opener
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    request = Request('https://graph.microsoft.com/v1.0' + path,
                      headers={'Authorization': 'Bearer ' + token['access_token']})
    with build_opener(NoRedirect).open(request, timeout=30) as response:
        return json.load(response)


def folder_target(token, value):
    drive = graph(token, '/me/drive')
    if drive.get('driveType') != 'personal':
        raise ValueError('Sign in with your personal OneDrive account')
    target = {'drive_id': drive['id'], 'drive_type': 'personal'}
    if value.startswith('https://'):
        url = urlsplit(value)
        if url.hostname not in {'1drv.ms', 'onedrive.live.com', 'onedrive.com'} or url.username or url.password:
            raise ValueError('Use a personal OneDrive folder link or a folder path')
        encoded = 'u!' + base64.urlsafe_b64encode(value.encode()).decode().rstrip('=')
        item = graph(token, '/shares/' + encoded + '/driveItem')
        if 'folder' not in item or item.get('parentReference', {}).get('driveId', '').lower() != drive['id'].lower():
            raise ValueError('Choose a folder owned by the signed-in personal OneDrive account')
        target['root_folder_id'] = item['id']
        return target, '', item['name']
    path = PurePosixPath(value.strip('/'))
    if (not value.strip('/') or value.startswith('/') or ':' in value or '\\' in value
            or '..' in path.parts or any(ord(c) < 32 for c in value)):
        raise ValueError('Use a relative folder path inside OneDrive')
    return target, path.as_posix(), path.as_posix()


def connect(config):
    if not shutil.which('rclone'):
        command(['apt-get', 'update'], timeout=600)
        command(['apt-get', 'install', '-y', 'rclone'], timeout=600)
    version = re.search(r'\d+\.\d+\.\d+', command(['rclone', 'version'], timeout=30))
    if not version:
        raise ValueError('Could not identify the installed rclone version.')
    print('Open a separate Windows PowerShell window and run:')
    print(f"& ([scriptblock]::Create((irm '{CONNECT}'))) -RcloneVersion '{version.group()}'")
    print('Sign into your personal Microsoft account. Paste the copied token only at the hidden prompt.')
    try:
        token = json.loads(getpass.getpass('OneDrive connection token (hidden): '))
    except ValueError:
        raise ValueError('The copied OneDrive token is invalid. Rerun the PowerShell helper.') from None
    if not isinstance(token, dict) or not all(isinstance(token.get(k), str) and token[k]
                                             for k in ('access_token', 'refresh_token')):
        raise ValueError('The copied OneDrive token is incomplete.')
    value = input(f'OneDrive folder link or path [{DEFAULT_FOLDER}]: ').strip() or DEFAULT_FOLDER
    try:
        options, path, _ = folder_target(token, value)
    except OSError:
        raise ValueError('Microsoft could not resolve the folder. Check the account or use its OneDrive path.') from None
    settings = configparser.RawConfigParser()
    settings['media_onedrive'] = {'type': 'onedrive', 'token': json.dumps(token), **options}
    stream = io.StringIO()
    settings.write(stream)
    manage.atomic(config, stream.getvalue())
    remote = 'media_onedrive:' + path
    rc(config, 'lsjson', remote, '--files-only')
    return remote


def remote_file(folder, name):
    return folder.rstrip('/') + ('' if folder.endswith(':') else '/') + name


def files(config, folder):
    rows = json.loads(rc(config, 'lsjson', folder, '--files-only'))
    return {row['Name'] for row in rows if row.get('Size', 0) > 0}


def complete(config, folder):
    names = files(config, folder)
    return sorted((name for name in names if ARCHIVE.fullmatch(name)
                   and name + '.sha256' in names), reverse=True)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def download(config, remote, directory):
    daily = remote_file(remote, MANAGED)
    # The first restore may contain only an older archive placed in the folder manually.
    daily_exists = any(row.get('Name') == MANAGED for row in
                       json.loads(rc(config, 'lsjson', remote, '--dirs-only')))
    managed = complete(config, daily) if daily_exists else []
    manual = [name for name in files(config, remote) if ARCHIVE.fullmatch(name)]
    candidates = sorted([(name, daily, True) for name in managed] +
                        [(name, remote, False) for name in manual], reverse=True)
    if not candidates:
        raise ValueError('No completed media server archive found in this OneDrive folder.')
    for index, (name, _, _) in enumerate(candidates, 1):
        print(f'{index}. {name}')
    choice = input('Restore backup [1]: ').strip() or '1'
    if not choice.isdecimal() or not 1 <= int(choice) <= len(candidates):
        raise ValueError('Select a listed OneDrive backup number.')
    name, folder, verified = candidates[int(choice) - 1]
    archive = directory / name
    rc(config, 'copyto', remote_file(folder, name), archive)
    if not archive.is_file() or not archive.stat().st_size:
        raise ValueError('OneDrive returned an empty backup.')
    if verified:
        marker = rc(config, 'cat', remote_file(folder, name + '.sha256'), '--count', '66').strip()
        if not re.fullmatch(r'[0-9a-f]{64}', marker) or digest(archive) != marker:
            raise ValueError('The downloaded backup failed its checksum. Select an earlier archive.')
    return archive


def configure(config, remote, secret):
    prepare_directory(ROOT)
    manage.atomic(CONFIG, config.read_text())
    manage.atomic(TARGET, remote + '\n')
    manage.atomic(SECRET, secret.decode('utf-8'))
    manage.atomic(UNITS / SERVICE, """[Unit]
Description=Encrypted media server OneDrive backup
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/media-vps cloud-backup now
UMask=0077
TimeoutStartSec=4h
""", 0o644)
    manage.atomic(UNITS / TIMER, f"""[Unit]
Description=Daily midnight UK media server OneDrive backup

[Timer]
OnCalendar=*-*-* 00:00:00 Europe/London
Persistent=true
AccuracySec=1s
Unit={SERVICE}

[Install]
WantedBy=timers.target
""", 0o644)
    command(['systemctl', 'daemon-reload'])
    command(['systemctl', 'enable', '--now', TIMER])
    print('OneDrive backups scheduled daily at 00:00 Europe/London.')


def restore(args, installer):
    with tempfile.TemporaryDirectory(prefix='media-onedrive-restore-') as temporary:
        directory = Path(temporary)
        config = directory / 'rclone.conf'
        remote = connect(config)
        args.restore = download(config, remote, directory)
        secret = manage.passphrase()
        installer(args, restore_secret=secret)
        configure(config, remote, secret)


@contextmanager
def snapshot_lock():
    with open('/run/lock/media-server-operation.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another media-server operation is running. Retry the OneDrive backup.') from None
        yield


def run_backup():
    if not all(path.is_file() for path in (CONFIG, TARGET, SECRET)):
        raise ValueError('OneDrive is not configured. Run sudo media-vps cloud-backup setup.')
    daily = remote_file(TARGET.read_text().strip(), MANAGED)
    pending = ROOT / 'pending'
    local = ROOT / 'completed'
    prepare_directory(pending)
    prepare_directory(local)
    archive = next((p for p in pending.iterdir() if ARCHIVE.fullmatch(p.name)), None)
    if archive is None:
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        archive = pending / f'media-server-{stamp}.tar.gz.gpg'
        with snapshot_lock():
            manage.backup(manage.account('waqaar'), archive, secret=SECRET.read_bytes())
    rc(CONFIG, 'mkdir', daily)
    rc(CONFIG, 'copyto', archive, remote_file(daily, archive.name), '--checksum', '--immutable')
    rc(CONFIG, 'check', pending, daily, '--download', '--one-way', '--include', '/' + archive.name)
    with tempfile.TemporaryDirectory(prefix='media-onedrive-verify-') as temporary:
        marker = Path(temporary) / (archive.name + '.sha256')
        manage.atomic(marker, digest(archive) + '\n')
        rc(CONFIG, 'copyto', marker, remote_file(daily, marker.name), '--checksum', '--immutable')
    archive.replace(local / archive.name)
    print('Verified OneDrive backup: ' + archive.name)
    for name in complete(CONFIG, daily)[KEEP_CLOUD:]:
        rc(CONFIG, 'deletefile', remote_file(daily, name + '.sha256'))
        rc(CONFIG, 'deletefile', remote_file(daily, name))
    for path in sorted((p for p in local.iterdir() if ARCHIVE.fullmatch(p.name)),
                       reverse=True)[KEEP_LOCAL:]:
        path.unlink()


def operate(action, check_ready):
    if action == 'status':
        print(command(['systemctl', 'list-timers', '--all', TIMER, '--no-pager']).strip())
    elif action == 'disable':
        command(['systemctl', 'disable', '--now', TIMER])
    elif action == 'enable':
        if not CONFIG.is_file():
            raise ValueError('Configure OneDrive first.')
        command(['systemctl', 'enable', '--now', TIMER])
    else:
        check_ready()
        if action == 'setup':
            with tempfile.TemporaryDirectory(prefix='media-onedrive-connect-') as temporary:
                config = Path(temporary) / 'rclone.conf'
                remote = connect(config)
                secret = SECRET.read_bytes() if SECRET.is_file() else manage.passphrase(confirm=True)
                configure(config, remote, secret)
        if action == 'now':
            run_backup()
