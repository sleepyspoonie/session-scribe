"""The GitHub Action's side: python cloud.py <path to the data repo checkout>

Runs when the laptop uploads a session's audio, when someone clicks Ask for changes, Move to… or
Try again on the web page, and once an hour to pick up where the last run stopped.

- Transcribes uploaded audio with Groq. On the free tier Groq allows about two hours of audio
  per hour, so each run does what it can, saves its progress, and stops; the next hourly run
  carries on. Waiting inside a run would burn GitHub minutes for nothing.
- Settles the campaign from the names in the transcript, if nothing else did.
- Writes the draft, redrafts, moves sessions between campaigns, retries failures.
- Direct-messages the reviewers when a draft is ready or something breaks.

Needs these environment variables (set by the workflow from the repo's secrets):
ANTHROPIC_API_KEY, TRANSCRIBE_API_KEY, GITHUB_TOKEN, GITHUB_REPOSITORY, and optionally
TRANSCRIBE_BASE_URL and TRANSCRIBE_MODEL.
"""
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from scribe import shared
from scribe.datarepo import DataRepo
from scribe.github import Releases
from scribe.shared import CLOUD_STAGES
from scribe.synopsis import Writer
from scribe.transcribe import RateLimited, Transcriber, map_segments

log = logging.getLogger('scribe')
RUN_MINUTES = 40          # stop starting new work after this long
SAVE_EVERY_SECONDS = 240  # push transcription progress this often
MAX_WAIT_SECONDS = 90     # a longer rate-limit wait ends this run; the next hourly run resumes


class Cloud:
    def __init__(self, data_dir: Path):
        self.repo = DataRepo(data_dir, '')
        self.repo.git('config', 'user.name', 'Session Scribe')
        self.repo.git('config', 'user.email', 'session-scribe@users.noreply.github.com')
        self.releases = Releases(os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_TOKEN'])
        self.transcriber = Transcriber(
            os.environ.get('TRANSCRIBE_BASE_URL') or 'https://api.groq.com/openai/v1',
            os.environ.get('TRANSCRIBE_API_KEY', ''),
            os.environ.get('TRANSCRIBE_MODEL') or 'whisper-large-v3-turbo',
            max_wait=MAX_WAIT_SECONDS)
        self.writer = Writer(os.environ.get('ANTHROPIC_API_KEY', ''))
        self.deadline = time.time() + RUN_MINUTES * 60
        self.start = self.repo.git('rev-parse', 'HEAD').stdout.strip()

    def pending(self) -> list[tuple[str, str, dict]]:
        out = []
        for slug in self.repo.campaigns():
            for path in sorted(self.repo.file(f'campaigns/{slug}/sessions').glob('*/status.json')):
                st = json.loads(path.read_text(encoding='utf-8'))
                if st.get('processor') != 'github':
                    continue
                stage = st.get('stage')
                waiting = st.get('retryAfter') and time.time() < st['retryAfter']
                if st.get('moveTo') and stage not in ('recording', 'waiting', 'exporting'):
                    out.append((slug, st['id'], st))
                elif stage == 'error' and st.get('retry'):
                    out.append((slug, st['id'], st))
                elif stage in CLOUD_STAGES and not waiting:
                    out.append((slug, st['id'], st))
        return out

    def run(self) -> None:
        stuck = set()
        while time.time() < self.deadline:
            self.repo.pull()
            work = [w for w in self.pending() if (w[0], w[1]) not in stuck]
            if not work:
                break
            for slug, sid, st in work:
                if time.time() >= self.deadline:
                    break
                if not self.advance(slug, sid, st):
                    stuck.add((slug, sid))
        self.notify()

    def advance(self, slug: str, sid: str, st: dict) -> bool:
        """Returns False when this session can't go further in this run."""
        target = st.get('moveTo')
        if target and target != slug and target in self.repo.campaigns():
            self.move(slug, sid, target, 'someone moved it here')
            return True
        if st.get('stage') == 'error':
            st = shared.reset_for_retry(self.repo, slug, sid, st)
        stage = st.get('stage')
        try:
            if stage == 'transcribing':
                return self.transcribe(slug, st)
            if stage == 'drafting':
                if not st.get('campaignLocked') and st.get('source') != 'outline':
                    segments = self.repo.read_json(f'{self.repo.session_dir(slug, sid)}/segments.json', [])
                    if shared.decide_by_names(self.repo, slug, sid, segments, self.move):
                        return True
                    st = self.repo.status(slug, sid)
                shared.draft(self.repo, self.writer, slug, st)
                return True
            if stage == 'redraft':
                shared.draft(self.repo, self.writer, slug, st, redraft=True)
                return True
        except Exception as e:
            shared.fail(self.repo, slug, sid, stage, e)
            return False
        return False

    def move(self, slug: str, sid: str, target: str, reason: str, lock: bool = True) -> None:
        new_sid = self.repo.move_session(slug, sid, target, reason, lock)
        log.info('Moved %s/%s to %s/%s (%s)', slug, sid, target, new_sid, reason)

    def transcribe(self, slug: str, st: dict) -> bool:
        sid = st['id']
        sdir = self.repo.session_dir(slug, sid)
        manifest = self.repo.read_json(f'{sdir}/audio_manifest.json')
        if not manifest:
            raise RuntimeError('The audio list for this session is missing')
        done = self.repo.read_json(f'{sdir}/transcribe_progress.json', {})
        total = sum(len(t['chunks']) for t in manifest['tracks'])
        prompt = shared.whisper_hint(self.repo, slug, bool(st.get('campaignLocked')))
        assets = None
        last_save = time.time()

        def save():
            changes = {'progress': {'done': len(done), 'total': total}}
            self.repo.update_status(slug, sid, f'{slug}: {sid} transcribing {len(done)}/{total}', changes,
                                    files={'transcribe_progress.json': json.dumps(done, ensure_ascii=False)})

        with tempfile.TemporaryDirectory() as tmp:
            for track in manifest['tracks']:
                for chunk in track['chunks']:
                    name = chunk['asset']
                    if name in done:
                        continue
                    if time.time() >= self.deadline:
                        save()
                        return False
                    if assets is None:
                        assets = self.releases.assets(manifest['release'])
                    if name not in assets:
                        raise RuntimeError(f'Audio piece {name} is missing from the upload')
                    path = Path(tmp) / name
                    self.releases.download(assets[name], path)
                    try:
                        result = self.transcriber.transcribe_chunk(path, prompt)
                    except RateLimited as e:
                        log.info('%s/%s: free-tier limit reached (%d s); stopping here, the next run resumes',
                                 slug, sid, e.wait)
                        save()
                        return False
                    finally:
                        path.unlink(missing_ok=True)
                    done[name] = map_segments(result, chunk['pieces'])
                    if time.time() - last_save > SAVE_EVERY_SECONDS:
                        save()
                        last_save = time.time()

        segments = []
        for track in manifest['tracks']:
            # Older uploads carry each speaker's avatar image; keep it off every transcript line.
            user = {k: v for k, v in track['user'].items() if k != 'avatar'}
            for chunk in track['chunks']:
                for s in done.get(chunk['asset'], []):
                    segments.append({'t': round(s['start'] + track['offset'], 2),
                                     'end': round(s['end'] + track['offset'], 2),
                                     'user': user, 'text': s['text']})

        def finish():
            self.repo.file(f'{sdir}/transcribe_progress.json').unlink(missing_ok=True)

        self.repo.update_status(slug, sid, f'{slug}: {sid} transcribed',
                                {'stage': 'drafting', 'progress': {'done': total, 'total': total},
                                 'attempts': 0, 'error': None, 'audioRelease': None},
                                files={'segments.json': json.dumps(segments, ensure_ascii=False)},
                                extra=finish)
        self.releases.delete(manifest['release'])
        log.info('%s/%s: transcribed %d pieces; audio deleted from GitHub', slug, sid, total)
        return True

    def notify(self) -> None:
        """Pushes made by an Action don't start other Actions, so ping reviewers from here.
        Only for what this run did: drafts ready and errors. Approved posts stay with notify.yml."""
        end = self.repo.git('rev-parse', 'HEAD').stdout.strip()
        if end == self.start:
            return
        script = self.repo.file('.github/scripts/notify.py')
        if script.exists():
            subprocess.run([sys.executable, str(script), self.start, end], cwd=self.repo.path,
                           env=dict(os.environ, ONLY_STAGES='review,error'), check=False)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    Cloud(Path(sys.argv[1]).resolve()).run()
