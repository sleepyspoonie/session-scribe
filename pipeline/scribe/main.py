"""The laptop's main loop. Every minute or so:

1. Pull the data repo (picks up cast/glossary edits and clicks from the web page).
2. Look for new Craig recordings and attach each one to a session.
3. Move each session along: wait for the recording to end, export each speaker's audio from
   Craig, cut the silence, and upload it to GitHub, which does the slow part (transcribing and
   writing the draft) without the laptop. With PROCESS_ON=laptop in .env, the laptop does that too.

Stages: recording -> waiting -> exporting -> transcribing -> drafting -> review -> approved.
The web page can also set 'redraft' (with feedback), ask for a retry after an 'error', or move a
session to another campaign.
"""
import json
import logging
import logging.handlers
import shutil
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from . import audio, shared
from .config import load
from .craig import Craig, CraigUnavailable, track_number
from .events import bot_token_from_craig, event_for_recording, send_dms
from .datarepo import DataRepo
from .github import Releases, repo_from_url, token_from_git
from .shared import CLOUD_STAGES, UNSETTLED
from .synopsis import Writer
from .transcribe import Transcriber

log = logging.getLogger('scribe')


def setup_logging(work_dir: Path) -> None:
    fmt = logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s')
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.handlers.RotatingFileHandler(work_dir / 'scribe.log', maxBytes=2_000_000, backupCount=3,
                                              encoding='utf-8')
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(fh)
    root.addHandler(sh)


class State:
    """Local memory of which Craig recordings we've already handled."""

    def __init__(self, path: Path):
        self.path = path
        self.data = json.loads(path.read_text()) if path.exists() else None

    @property
    def fresh(self) -> bool:
        return self.data is None

    def init(self, existing: list[str]) -> None:
        self.data = {'recordings': {rid: {'ignored': 'existed before setup'} for rid in existing}}
        self.save()

    def get(self, rid: str):
        return self.data['recordings'].get(rid)

    def set(self, rid: str, value: dict) -> None:
        self.data['recordings'][rid] = value
        self.save()

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, indent=1))


class Scribe:
    def __init__(self):
        self.cfg = load()
        setup_logging(self.cfg.work_dir)
        self.repo = DataRepo(self.cfg.data_repo_dir, self.cfg.data_repo_url)
        self.craig = Craig(self.cfg.craig_dir, self.cfg.craig_url)
        self.transcriber = Transcriber(self.cfg.transcribe_base_url, self.cfg.transcribe_api_key,
                                       self.cfg.transcribe_model)
        self.writer = Writer(self.cfg.anthropic_api_key) if self.cfg.anthropic_api_key else None
        self.cloud = self.cfg.process_on == 'github'
        self.state = State(self.cfg.work_dir / 'state.json')
        self.bot_token = self.cfg.discord_bot_token or bot_token_from_craig(self.cfg.craig_dir)

    # ---------- main loop ----------
    def run(self) -> None:
        self.repo.ensure_cloned()
        if self.state.fresh:
            existing = self.craig.recording_ids()
            self.state.init(existing)
            log.info('First run: skipping %d recordings that already existed', len(existing))
        log.info('Session Scribe running. Watching %s', self.craig.rec_dir)
        while True:
            try:
                self.tick()
            except Exception:
                log.error('Unexpected problem, will try again next round:\n%s', traceback.format_exc())
            time.sleep(self.cfg.poll_seconds)

    def tick(self) -> None:
        self.repo.pull()
        self.find_new_recordings()
        for slug, sid in self.repo.active_sessions():
            self.advance(slug, sid)

    # ---------- new recordings ----------
    def find_new_recordings(self) -> None:
        for rid in self.craig.recording_ids():
            if self.state.get(rid):
                continue
            info = self.craig.info(rid)
            started = _parse_time(info['startTime'])
            joined = self._session_to_join(started, str(info.get('channel')))
            if joined:
                slug, sid = joined
                self.repo.update_status(slug, sid, f'{slug}: {sid} gets recording {rid}',
                                        {'recordings': self.repo.status(slug, sid).get('recordings', []) + [rid],
                                         'stage': 'recording'})
            else:
                # Look up the Discord event now, while it's still listed (finished events disappear).
                event = event_for_recording(self.bot_token, str(info.get('guild')), str(info.get('channel')), started)
                slug, reason, settled = self._pick(rid, event=event)
                local_date = started.astimezone().strftime('%Y-%m-%d')
                sid = self.repo.create_session(slug, rid, local_date, reason if settled else UNSETTLED,
                                               event=event)['id']
            self.state.set(rid, {'campaign': slug, 'session': sid})
            log.info('Recording %s -> %s/%s', rid, slug, sid)

    def _pick(self, *rids: str, event: dict | None = None) -> tuple[str, str, bool]:
        """Which campaign these recordings belong to, judged by channel, /notes, who was there, and the day."""
        first = self.craig.info(rids[0])
        users = [u for r in rids for u in self.craig.users(r)]
        weekday = _parse_time(first['startTime']).astimezone().strftime('%a')
        notes = []
        for r in rids:
            try:
                notes.append(self.craig.table_notes(r, self.craig.info(r)['key']))
            except CraigUnavailable:
                pass
        return self.repo.pick_campaign(str(first.get('channel')), users, weekday, '\n'.join(notes), event)

    def _session_to_join(self, started: datetime, channel: str) -> tuple[str, str] | None:
        """A recording in the same voice channel that starts soon after the last one ended (Craig
        restarted, someone rejoined) belongs to the same session, as long as we haven't started
        processing it."""
        gap_h = float(self.repo.settings().get('sameSessionGapHours', 3))
        for slug in self.repo.active_campaigns():
            for entry in self.repo.index(slug):
                if entry.get('stage') not in ('recording', 'waiting'):
                    continue
                st = self.repo.status(slug, entry['id'])
                recs = [r for r in st.get('recordings', []) if (self.craig.rec_dir / f'{r}.ogg.info').exists()]
                if not any(str(self.craig.info(r).get('channel')) == channel for r in recs):
                    continue
                last = max((self.craig.last_write(r) for r in recs), default=0)
                if started.timestamp() - last <= gap_h * 3600:
                    return slug, entry['id']
        return None

    def move(self, slug: str, sid: str, target: str, reason: str, lock: bool = True) -> None:
        recs = self.repo.status(slug, sid).get('recordings', [])
        new_sid = self.repo.move_session(slug, sid, target, reason, lock)
        for rid in recs:
            self.state.set(rid, {'campaign': target, 'session': new_sid})
        old_work = self.cfg.work_dir / slug / sid
        if old_work.exists():
            (self.cfg.work_dir / target).mkdir(parents=True, exist_ok=True)
            old_work.rename(self.cfg.work_dir / target / new_sid)
        log.info('Moved %s/%s to %s/%s (%s)', slug, sid, target, new_sid, reason)

    # ---------- per-session work ----------
    def advance(self, slug: str, sid: str) -> None:
        st = self.repo.status(slug, sid)
        if st.get('processor') == 'github' and (
                st.get('stage') in CLOUD_STAGES or st.get('failedStage') in CLOUD_STAGES
                or (st.get('moveTo') and st.get('stage') not in ('recording', 'waiting', 'exporting'))):
            return  # GitHub has this one
        target = st.get('moveTo')
        if target and target != slug and target in self.repo.campaigns():
            self.move(slug, sid, target, 'someone moved it here')
            return
        stage = st.get('stage')
        if stage == 'error':
            if not st.get('retry'):
                return
            st = shared.reset_for_retry(self.repo, slug, sid, st)
            stage = st['stage']
        if st.get('retryAfter') and time.time() < st['retryAfter']:
            return
        try:
            if stage in ('recording', 'waiting'):
                self.check_finished(slug, st)
            elif stage == 'redraft':
                shared.draft(self.repo, self.writer, slug, st, redraft=True)
            elif stage in ('exporting', 'transcribing', 'drafting'):
                self.process(slug, st)
        except CraigUnavailable as e:
            log.warning('%s/%s: Craig is not reachable right now (%s); will try again', slug, sid, e)
        except Exception as e:
            shared.fail(self.repo, slug, sid, stage, e)

    def alert_if_dropped(self, slug: str, st: dict, recs: list[str]) -> None:
        """Craig doesn't come back by itself after losing its connection mid-call; it only rejoins
        when someone joins the channel. DM the reviewers right away so someone can do that.
        Keeps trying each round for half an hour, since the internet may still be down."""
        rid = recs[-1]
        mem = self.state.get(rid) or {}
        if mem.get('dropAlert') in ('sent', 'none'):
            return
        reason = self.craig.drop_reason(rid)
        if not reason:
            self.state.set(rid, dict(mem, dropAlert='none'))
            return
        ended = self.craig.last_write(rid)
        if time.time() - ended > 30 * 60:
            self.state.set(rid, dict(mem, dropAlert='none'))
            return
        reviewers = [str(x) for x in self.repo.settings().get('reviewerDiscordIds', [])]
        at = datetime.fromtimestamp(ended).strftime('%I:%M %p').lstrip('0')
        text = (f'**Craig stopped recording at {at}** because it lost its connection to Discord ({reason}).\n'
                'If you\'re still playing, have someone leave the voice channel and rejoin it, and Craig '
                'will start a new recording. If that happens within the hour, it\'s added to the same session.')
        if send_dms(self.bot_token, reviewers, text):
            log.warning('%s/%s: Craig dropped out (%s); told the reviewers', slug, st['id'], reason)
            self.state.set(rid, dict(mem, dropAlert='sent'))

    def check_finished(self, slug: str, st: dict) -> None:
        sid = st['id']
        settings = self.repo.settings()
        recs = st.get('recordings', [])
        live = False
        total = 0.0
        for rid in recs:
            key = self.craig.info(rid)['key']
            info = self.craig.status(rid, key)
            live = live or bool(info.get('live'))
            total += float(info.get('duration') or 0)
        if live:
            if st['stage'] != 'recording':
                self.repo.update_status(slug, sid, f'{slug}: {sid} recording again', {'stage': 'recording'})
            return
        self.alert_if_dropped(slug, st, recs)
        quiet_for = time.time() - max(self.craig.last_write(r) for r in recs)
        settle = float(settings.get('settleMinutes', 20))
        if any((self.state.get(r) or {}).get('dropAlert') == 'sent' for r in recs):
            settle = max(settle, 60)  # Craig dropped out mid-call: give people time to bring it back
        if quiet_for < settle * 60:
            if st['stage'] != 'waiting':
                self.repo.update_status(slug, sid, f'{slug}: {sid} recording ended', {'stage': 'waiting'})
            return
        if total < float(settings.get('minRecordingMinutes', 30)) * 60:
            log.info('%s/%s is only %.0f minutes long; not a session, removing it', slug, sid, total / 60)
            self.repo.delete_session(slug, sid, 'too short to be a session')
            for rid in recs:
                self.state.set(rid, {'ignored': 'too short'})
            return
        if not st.get('campaignLocked'):
            # Decide again now that everyone who was in the call (and any /note) is known.
            target, reason, settled = self._pick(*recs, event=st.get('discordEvent'))
            if target != slug:
                self.move(slug, sid, target, reason if settled else UNSETTLED, lock=settled)
                return
            if settled:
                st = self.repo.update_status(slug, sid, f'{slug}: {sid} campaign settled',
                                             {'campaignLocked': True, 'campaignReason': reason})
        st = self.repo.update_status(slug, sid, f'{slug}: {sid} processing',
                                     {'stage': 'exporting', 'durationMinutes': round(total / 60)})
        self.process(slug, st)

    def process(self, slug: str, st: dict) -> None:
        sid = st['id']
        work = self.cfg.work_dir / slug / sid
        work.mkdir(parents=True, exist_ok=True)
        recs = st.get('recordings', [])
        # 1. export + chunk every track
        if st['stage'] == 'exporting':
            jobs = self._prepare_tracks(slug, sid, recs, work)
            if self.cloud:
                self.upload(slug, st, jobs, work)
                return
            total = sum(len(j['chunks']) for j in jobs)
            st = self.repo.update_status(slug, sid, f'{slug}: {sid} transcribing',
                                         {'stage': 'transcribing', 'progress': {'done': 0, 'total': total},
                                          'attempts': 0, 'error': None})

        # 2. transcribe
        if st['stage'] == 'transcribing':
            prompt = shared.whisper_hint(self.repo, slug, bool(st.get('campaignLocked')))
            jobs = self._prepare_tracks(slug, sid, recs, work)
            total = sum(len(j['chunks']) for j in jobs)
            done = sum(1 for j in jobs for c in j['chunks'] if c.with_suffix('.result.json').exists())
            last_push = time.time()
            counter = {'done': done}

            def progress():
                nonlocal last_push
                counter['done'] += 1
                if time.time() - last_push > 300:
                    self.repo.update_status(slug, sid, f'{slug}: {sid} transcribing {counter["done"]}/{total}',
                                            {'progress': {'done': counter['done'], 'total': total}})
                    last_push = time.time()

            first_start = min(_parse_time(self.craig.info(r)['startTime']) for r in recs)
            segments, users = [], []
            for j in jobs:
                offset = (_parse_time(self.craig.info(j['rid'])['startTime']) - first_start).total_seconds()
                segs = self.transcriber.transcribe_track(j['dir'], j['chunks'], prompt, progress)
                for s in segs:
                    segments.append({'t': round(s['start'] + offset, 2), 'end': round(s['end'] + offset, 2),
                                     'user': j['user'], 'text': s['text']})
                users.append(j['user'])
            notes = '\n\n'.join(filter(None, (self.craig.table_notes(r, self.craig.info(r)['key']) for r in recs)))
            (work / 'segments.json').write_text(json.dumps(segments), encoding='utf-8')
            (work / 'table_notes.txt').write_text(notes, encoding='utf-8')
            st = self.repo.update_status(
                slug, sid, f'{slug}: {sid} transcribed',
                {'stage': 'drafting', 'progress': {'done': total, 'total': total}, 'attempts': 0, 'error': None},
                files={'segments.json': json.dumps(segments, ensure_ascii=False),
                       'table_notes.txt': notes},
                extra=lambda: self.repo.add_unknown_cast(slug, users))

        # 3. if nothing else placed this session, let the names in the transcript decide
        if st['stage'] == 'drafting' and not st.get('campaignLocked'):
            segments = self.repo.read_json(f'{self.repo.session_dir(slug, sid)}/segments.json', [])
            if shared.decide_by_names(self.repo, slug, sid, segments, self.move):
                return
            st = self.repo.status(slug, sid)

        # 4. draft
        if st['stage'] == 'drafting':
            shared.draft(self.repo, self.writer, slug, st)
            shutil.rmtree(self.cfg.work_dir / slug / sid, ignore_errors=True)

    def _prepare_tracks(self, slug: str, sid: str, recs: list[str], work: Path) -> list[dict]:
        # Bots (like a music bot) are already left out by Craig's user list. People marked
        # "Don't transcribe" on the Cast page are skipped too.
        skip = [c for c in self.repo.cast(slug) if (c.get('role') or '').lower() == 'skip']
        skip_ids = {str(c.get('discordId')) for c in skip if c.get('discordId')}
        skip_names = {(c.get('discordName') or '').lower() for c in skip if c.get('discordName')}
        jobs = []
        for rid in recs:
            info = self.craig.info(rid)
            users = {u['track']: u for u in self.craig.users(rid)
                     if str(u['id']) not in skip_ids and u['username'].lower() not in skip_names}
            tracks = self.craig.export_tracks(rid, info['key'], work / rid / 'tracks')
            for track in tracks:
                n = track_number(track)
                if n not in users:
                    continue
                tdir = work / rid / f'track-{n}'
                plan = tdir / 'plan.json'
                if plan.exists():
                    chunk_files = sorted(tdir.glob('chunk-*.mp3'))
                else:
                    intervals = audio.speech_intervals(track)
                    chunks = audio.plan_chunks(intervals)
                    chunk_files = audio.write_chunks(track, chunks, tdir) if chunks else []
                    speech = sum(i[1] - i[0] for i in intervals)
                    plan.write_text(json.dumps({'speechSeconds': round(speech), 'chunks': len(chunk_files)}))
                    log.info('%s/%s track %s (%s): %.0f min of speech in %d chunks', slug, sid, n,
                             users[n]['username'], speech / 60, len(chunk_files))
                jobs.append({'rid': rid, 'user': users[n], 'dir': tdir, 'chunks': chunk_files})
        return jobs

    def upload(self, slug: str, st: dict, jobs: list[dict], work: Path) -> None:
        """Hand the session to GitHub: upload the trimmed audio to a private draft release and
        record what's in it. From here on the laptop can be off."""
        sid = st['id']
        recs = st.get('recordings', [])
        releases = Releases(repo_from_url(self.cfg.data_repo_url), token_from_git())
        rel_file = work / 'release.json'
        if rel_file.exists():
            release_id = json.loads(rel_file.read_text())['id']
        else:
            release_id = releases.create(f'audio-{slug}-{sid}-{int(time.time())}')
            rel_file.write_text(json.dumps({'id': release_id}))
        have = releases.assets(release_id)

        first_start = min(_parse_time(self.craig.info(r)['startTime']) for r in recs)
        tracks, users, uploaded = [], [], 0
        for j in jobs:
            offset = (_parse_time(self.craig.info(j['rid'])['startTime']) - first_start).total_seconds()
            chunks = []
            for c in j['chunks']:
                name = f"{j['rid']}-t{j['user']['track']}-{c.name}"
                if name not in have:
                    releases.upload(release_id, c, name)
                    uploaded += 1
                chunks.append({'asset': name, 'pieces': json.loads(c.with_suffix('.json').read_text())})
            tracks.append({'rid': j['rid'], 'user': j['user'], 'offset': round(offset, 2), 'chunks': chunks})
            users.append(j['user'])
        total = sum(len(t['chunks']) for t in tracks)
        log.info('%s/%s: uploaded %d audio pieces (%d total) for GitHub to transcribe', slug, sid, uploaded, total)
        notes = '\n\n'.join(filter(None, (self.craig.table_notes(r, self.craig.info(r)['key']) for r in recs)))
        manifest = {'release': release_id, 'tracks': tracks}
        self.repo.update_status(
            slug, sid, f'{slug}: {sid} audio uploaded, GitHub takes it from here',
            {'stage': 'transcribing', 'processor': 'github', 'audioRelease': release_id,
             'progress': {'done': 0, 'total': total}, 'attempts': 0, 'error': None},
            files={'audio_manifest.json': json.dumps(manifest, ensure_ascii=False),
                   'table_notes.txt': notes},
            extra=lambda: self.repo.add_unknown_cast(slug, users))
        shutil.rmtree(work, ignore_errors=True)


def _parse_time(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def main() -> None:
    Scribe().run()


if __name__ == '__main__':
    main()
