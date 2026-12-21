"""Talks to a self-hosted Craig: reads its recording files and uses its local download service
(the same one behind Craig's download page) to export one audio file per speaker."""
import json
import logging
import time
import zipfile
from pathlib import Path

import requests

log = logging.getLogger(__name__)


class CraigUnavailable(Exception):
    pass


# In Craig's .info file, "guild" and "channel" are display names; the IDs are under *Extra.
def guild_id(info: dict) -> str:
    return str((info.get('guildExtra') or {}).get('id') or '')


def channel_id(info: dict) -> str:
    return str((info.get('channelExtra') or {}).get('id') or info.get('channel') or '')


class Craig:
    def __init__(self, craig_dir: Path, url: str):
        self.rec_dir = craig_dir / 'craig-data' / 'rec'
        self.url = url

    def recording_ids(self) -> list[str]:
        if not self.rec_dir.exists():
            return []
        return sorted(p.name[: -len('.ogg.info')] for p in self.rec_dir.glob('*.ogg.info'))

    def info(self, rid: str) -> dict:
        return json.loads((self.rec_dir / f'{rid}.ogg.info').read_text(encoding='utf-8'))

    def users(self, rid: str) -> list[dict]:
        raw = (self.rec_dir / f'{rid}.ogg.users').read_text(encoding='utf-8')
        records = json.loads('{' + raw + '}')
        # Craig stores each avatar as an inline image of a few hundred KB; it's never used here, and
        # copied onto every transcript line it made a 100-minute session's transcript 660 MB.
        users = [dict({k: v for k, v in u.items() if k != 'avatar'}, track=int(t))
                 for t, u in records.items() if int(t) != 0]
        return [u for u in users if not u.get('bot')]

    def last_write(self, rid: str) -> float:
        """When Craig last wrote audio for this recording (seconds since epoch)."""
        data = self.rec_dir / f'{rid}.ogg.data'
        return data.stat().st_mtime if data.exists() else (self.rec_dir / f'{rid}.ogg.info').stat().st_mtime

    def drop_reason(self, rid: str) -> str | None:
        """If Craig stopped this recording because something went wrong (lost connection, failed
        reconnect) rather than because everyone left, the log line that says so."""
        log_file = self.rec_dir / f'{rid}.ogg.log'
        if not log_file.exists():
            return None
        with open(log_file, 'rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 8000))
            tail = f.read().decode('utf-8', 'replace').splitlines()[-12:]
        if any('Autorecord stopped' in line or 'stopped the recording' in line.lower() for line in tail):
            return None
        for line in reversed(tail):
            if any(k in line.lower() for k in ('error:', 'voice ws close', 'reconnect', 'timeout reached',
                                               'size limit', 'encryption')):
                return line.split('>: ', 1)[-1].strip()[:200]
        return None

    def _get(self, path: str, **kw) -> requests.Response:
        try:
            return requests.get(f'{self.url}{path}', timeout=60, **kw)
        except requests.RequestException as e:
            raise CraigUnavailable(str(e)) from e

    def status(self, rid: str, key: str) -> dict:
        """{'live': bool, 'duration': seconds or None, 'users': [...]}"""
        r = self._get(f'/api/v1/recordings/{rid}', params={'key': key})
        if r.status_code != 200:
            raise CraigUnavailable(f'Craig said {r.status_code}: {r.text[:200]}')
        data = r.json()
        if data.get('duration') is None and not data.get('live'):
            # This endpoint only includes the length once Craig has worked it out and cached it,
            # which it doesn't do by itself. Ask for it directly, so a recording isn't mistaken
            # for 0 minutes long.
            d = self._get(f'/api/v1/recordings/{rid}/duration', params={'key': key})
            if d.status_code != 200 or d.json().get('duration') is None:
                raise CraigUnavailable(f'Craig could not say how long {rid} is ({d.status_code}: {d.text[:200]})')
            data['duration'] = d.json()['duration']
        return data

    def table_notes(self, rid: str, key: str) -> str:
        """Anything noted with Craig's /note command, one per line with its timestamp."""
        r = self._get(f'/api/v1/recordings/{rid}/info.txt', params={'key': key})
        if r.status_code != 200 or 'Notes:' not in r.text:
            return ''
        notes = r.text.split('Notes:', 1)[1]
        return '\n'.join(line.strip() for line in notes.splitlines() if line.strip())

    def export_tracks(self, rid: str, key: str, dest: Path) -> list[Path]:
        """Export the recording as one FLAC per speaker into `dest`. Reuses an earlier export."""
        dest.mkdir(parents=True, exist_ok=True)
        done = dest / '.exported'
        if done.exists():
            return sorted(dest.glob('*.flac'))

        job_url = f'{self.url}/api/v1/recordings/{rid}/job'
        try:
            r = requests.post(job_url, params={'key': key}, timeout=60,
                              json={'type': 'recording', 'options': {'container': 'zip', 'format': 'flac'}})
        except requests.RequestException as e:
            raise CraigUnavailable(str(e)) from e
        if r.status_code != 200:
            # Fine if an export is already underway (say, after a restart); anything else is a real error.
            existing = self._get(f'/api/v1/recordings/{rid}/job', params={'key': key}).json().get('job')
            if not existing or existing['status'] not in ('queued', 'running', 'complete'):
                raise RuntimeError(f'Craig refused the export: {r.status_code} {r.text[:200]}')

        job = None
        deadline = time.time() + 4 * 3600
        while time.time() < deadline:
            job = self._get(f'/api/v1/recordings/{rid}/job', params={'key': key}).json().get('job')
            if job and job['status'] == 'complete':
                break
            if job and job['status'] in ('error', 'cancelled'):
                raise RuntimeError(f'Craig export {job["status"]}')
            time.sleep(15)
        else:
            raise RuntimeError('Craig export took more than 4 hours')

        zip_path = dest / 'export.zip'
        log.info('Downloading %s (%s bytes)', job['outputFileName'], job.get('outputSize'))
        with self._get(f'/dl/{job["outputFileName"]}', stream=True) as resp:
            resp.raise_for_status()
            with open(zip_path, 'wb') as f:
                for block in resp.iter_content(1 << 20):
                    f.write(block)
        with zipfile.ZipFile(zip_path) as z:
            for name in z.namelist():
                if name.lower().endswith('.flac'):
                    target = dest / Path(name).name
                    with z.open(name) as src, open(target, 'wb') as out:
                        while block := src.read(1 << 20):
                            out.write(block)
        zip_path.unlink()
        done.write_text('ok')
        return sorted(dest.glob('*.flac'))


def track_number(path: Path) -> int | None:
    """Craig names tracks like '3-username.flac'."""
    head = path.stem.split('-', 1)[0]
    return int(head) if head.isdigit() else None
