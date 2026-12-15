"""The private data repo: settings, cast, glossary and every session, kept in git.

The UI edits the same repo through GitHub's API, so every write here pulls first and
retries on a rejected push.
"""
import json
import logging
import shutil
import subprocess
import re
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

ACTIVE_STAGES = ('recording', 'waiting', 'exporting', 'transcribing', 'drafting', 'redraft', 'error')


def excerpt(text: str, limit: int = 150) -> str:
    """The opening of a synopsis, shown in the web page's session list."""
    flat = re.sub(r'\s+', ' ', re.sub(r'(?m)^[-#>*\s]+', '', text)).strip()
    if len(flat) <= limit:
        return flat
    cut = flat[:limit]
    return cut[:cut.rfind(' ')] + '…'


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class DataRepo:
    def __init__(self, path: Path, url: str):
        self.path = path
        self.url = url

    # ---------- git ----------
    # Commits are signed as Session Scribe whatever the laptop's own git settings say. A data repo
    # cloned by hand (setup guide, Step 1) has no name or email set, and git refuses to commit.
    IDENTITY = ('-c', 'user.name=Session Scribe', '-c', 'user.email=session-scribe@users.noreply.github.com')

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        result = subprocess.run(['git', *self.IDENTITY, *args], cwd=self.path, capture_output=True,
                                text=True, encoding='utf-8')
        if check and result.returncode != 0:
            raise RuntimeError(f'git {args[0]} failed: {(result.stderr or result.stdout).strip()[:500]}')
        return result

    def ensure_cloned(self) -> None:
        if (self.path / '.git').exists():
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        log.info('Cloning data repo into %s', self.path)
        subprocess.run(['git', 'clone', self.url, str(self.path)], check=True, capture_output=True, text=True)

    def _reset_to_remote(self) -> None:
        self.git('rebase', '--abort', check=False)
        self.git('fetch', 'origin')
        branch = self.git('rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()
        self.git('reset', '--hard', f'origin/{branch}')

    def pull(self) -> None:
        result = self.git('pull', '--rebase', '--autostash', check=False)
        if result.returncode != 0:
            log.warning('Pull failed, resetting to the remote copy: %s', result.stderr.strip())
            self._reset_to_remote()

    def transact(self, message: str, change: Callable[[], None], attempts: int = 4) -> None:
        """Pull, apply `change` to the working tree, commit and push. On a rejected push,
        throw away the local commit, pull again and reapply the change."""
        for attempt in range(1, attempts + 1):
            self.pull()
            change()
            self.git('add', '-A')
            if self.git('diff', '--cached', '--quiet', check=False).returncode == 0:
                return
            self.git('commit', '-m', message)
            push = self.git('push', check=False)
            if push.returncode == 0:
                return
            log.warning('Push rejected (attempt %d): %s', attempt, push.stderr.strip())
            self._reset_to_remote()
            time.sleep(2 * attempt)
        raise RuntimeError(f'Could not push "{message}" after {attempts} attempts')

    # ---------- files ----------
    def file(self, rel: str) -> Path:
        return self.path / rel

    def read_json(self, rel: str, default=None):
        p = self.file(rel)
        if not p.exists():
            return default
        return json.loads(p.read_text(encoding='utf-8'))

    def write_json(self, rel: str, obj) -> None:
        p = self.file(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')

    def read_text(self, rel: str, default: str = '') -> str:
        p = self.file(rel)
        return p.read_text(encoding='utf-8') if p.exists() else default

    def write_text(self, rel: str, text: str) -> None:
        p = self.file(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding='utf-8')

    # ---------- campaign data ----------
    def settings(self) -> dict:
        return self.read_json('settings.json', {})

    def campaigns(self) -> list[str]:
        root = self.file('campaigns')
        return sorted(p.name for p in root.iterdir() if (p / 'campaign.json').exists()) if root.exists() else []

    def campaign(self, slug: str) -> dict:
        return self.read_json(f'campaigns/{slug}/campaign.json', {})

    def cast(self, slug: str) -> list[dict]:
        return self.read_json(f'campaigns/{slug}/cast.json', [])

    def glossary(self, slug: str) -> list[dict]:
        return self.read_json(f'campaigns/{slug}/glossary.json', [])

    def index(self, slug: str) -> list[dict]:
        return self.read_json(f'campaigns/{slug}/index.json', [])

    def session_dir(self, slug: str, sid: str) -> str:
        return f'campaigns/{slug}/sessions/{sid}'

    def status(self, slug: str, sid: str) -> dict:
        return self.read_json(f'{self.session_dir(slug, sid)}/status.json', {})

    def active_campaigns(self) -> list[str]:
        return [s for s in self.campaigns() if self.campaign(s).get('active', True)] or self.campaigns()

    def campaign_names(self, slug: str) -> list[str]:
        """What people might call this campaign in a /note: its name, folder name and any aliases."""
        camp = self.campaign(slug)
        return [n for n in [camp.get('name'), slug, *camp.get('aliases', [])] if n]

    def _named_in(self, text: str, pool: list[str]) -> list[str]:
        return [s for s in pool if any(re.search(rf'(?<!\w){re.escape(n)}(?!\w)', text, re.I)
                                       for n in self.campaign_names(s))]

    def pick_campaign(self, channel_id: str, users: list[dict], weekday: str, notes: str = '',
                      event: dict | None = None) -> tuple[str, str, bool]:
        """Decide which running campaign a recording belongs to. Returns (slug, reason, settled).

        In order: a voice channel only one campaign lists; the Discord event running at the time,
        if its name or description names the campaign; a /note naming the campaign; the campaign
        with the most of its players in the call; the campaign that plays on this day of the week.
        If none of those settles it, it's not settled yet: the default for now, and the transcript
        gets checked for character and place names once it exists."""
        active = self.active_campaigns()
        by_channel = [s for s in active if str(channel_id) in [str(c) for c in self.campaign(s).get('voiceChannelIds', [])]]
        if len(by_channel) == 1:
            return by_channel[0], 'only it uses that voice channel', True
        pool = by_channel or active

        if event:
            named = self._named_in(event.get('name', ''), pool) or self._named_in(event.get('description', ''), pool)
            if len(named) == 1:
                return named[0], f'the Discord event "{event.get("name")}" names it', True

        if notes:
            named = self._named_in(notes, pool)
            if len(named) == 1:
                return named[0], 'a /note in Discord named it', True

        ids = {str(u.get('id')) for u in users}
        names = {(u.get('username') or '').lower() for u in users}
        scores = {}
        for s in pool:
            players = [c for c in self.cast(s) if (c.get('role') or 'player').lower() not in ('dm', 'skip')]
            scores[s] = sum(1 for c in players if (c.get('discordId') and str(c['discordId']) in ids)
                            or (c.get('discordName') and c['discordName'].lower() in names))
        best = max(scores.values(), default=0)
        leaders = [s for s in pool if scores[s] == best]
        if best > 0 and len(leaders) == 1:
            return leaders[0], f'{best} of its players were in the call', True
        if best > 0:
            pool = leaders

        on_day = [s for s in pool if weekday in self.campaign(s).get('playDays', [])]
        if len(on_day) == 1:
            long = {'Mon': 'Monday', 'Tue': 'Tuesday', 'Wed': 'Wednesday', 'Thu': 'Thursday', 'Fri': 'Friday',
                    'Sat': 'Saturday', 'Sun': 'Sunday'}.get(weekday, weekday)
            return on_day[0], f'it plays on {long}s', True
        if len(pool) == 1:
            return pool[0], 'it\'s the only running campaign', True
        default = self.settings().get('defaultCampaign')
        return (default if default in pool else pool[0]), 'it\'s the default campaign', False

    def campaign_name_hits(self, text: str) -> dict[str, Counter]:
        """Count each running campaign's own names (characters from its cast, plus its glossary)
        in a transcript. Names that two campaigns share are ignored."""
        sets = {}
        for s in self.active_campaigns():
            terms = {c['character'] for c in self.cast(s) if c.get('character')}
            terms |= {g['term'] for g in self.glossary(s) if g.get('term')}
            sets[s] = {t for t in terms if len(t) >= 3}
        lowered = {s: {t.lower() for t in ts} for s, ts in sets.items()}
        hits = {}
        for s, terms in sets.items():
            others = set().union(*(lowered[o] for o in sets if o != s)) if len(sets) > 1 else set()
            counter = Counter()
            for t in terms:
                if t.lower() in others:
                    continue
                n = len(re.findall(rf'(?<!\w){re.escape(t)}(?!\w)', text, re.I))
                if n:
                    counter[t] = n
            hits[s] = counter
        return hits

    def active_sessions(self) -> list[tuple[str, str]]:
        """Sessions that still need work, read from each status.json (the source of truth;
        index.json is just a summary for the UI)."""
        out = []
        for slug in self.campaigns():
            for path in sorted(self.file(f'campaigns/{slug}/sessions').glob('*/status.json')):
                try:
                    status = json.loads(path.read_text(encoding='utf-8'))
                except ValueError:
                    continue
                if status.get('stage') in ACTIVE_STAGES or status.get('moveTo'):
                    out.append((slug, path.parent.name))
        return out

    # ---------- writes (call inside transact) ----------
    def _upsert_index(self, slug: str, status: dict) -> None:
        index = self.index(slug)
        entry = {k: status.get(k) for k in ('id', 'number', 'title', 'book', 'date', 'stage')}
        entry['updatedAt'] = status.get('updatedAt')
        synopsis = self.read_text(f"{self.session_dir(slug, status['id'])}/synopsis.md")
        if synopsis:
            entry['excerpt'] = excerpt(synopsis)
        index = [e for e in index if e['id'] != status['id']] + [entry]
        index.sort(key=lambda e: e.get('number') or 0, reverse=True)
        self.write_json(f'campaigns/{slug}/index.json', index)

    def _write_status(self, slug: str, status: dict) -> None:
        status['updatedAt'] = now_iso()
        self.write_json(f"{self.session_dir(slug, status['id'])}/status.json", status)
        self._upsert_index(slug, status)

    def update_status(self, slug: str, sid: str, message: str, changes: dict | None = None,
                      files: dict[str, str] | None = None, extra: Callable[[], None] | None = None) -> dict:
        """Merge `changes` into the session's current status (as it is on GitHub right now),
        write any extra files, and push. Returns the new status."""
        result = {}

        def change():
            status = self.status(slug, sid)
            if not status:
                raise RuntimeError(f'Session {slug}/{sid} no longer exists')
            old_stage = status.get('stage')
            status.update(changes or {})
            if status.get('stage') != old_stage:
                status.setdefault('history', []).append({'stage': status['stage'], 'at': now_iso()})
            for rel, text in (files or {}).items():
                self.write_text(f'{self.session_dir(slug, sid)}/{rel}', text)
            if extra:
                extra()
            self._write_status(slug, status)
            result.clear()
            result.update(status)

        self.transact(message, change)
        return result

    def create_session(self, slug: str, recording_id: str, date: str, reason: str = '',
                       event: dict | None = None) -> dict:
        result = {}

        def change():
            index = self.index(slug)
            number = max([e.get('number') or 0 for e in index] or [0]) + 1
            sid = f'session-{number:04d}'
            status = {
                'id': sid, 'campaign': slug, 'number': number, 'title': f'Session {number}',
                'book': self.campaign(slug).get('currentBook'), 'date': date, 'stage': 'recording',
                'recordings': [recording_id], 'history': [{'stage': 'recording', 'at': now_iso()}],
                'campaignReason': reason, 'discordEvent': event,
            }
            if event and event.get('name'):
                status['eventName'] = event['name']
            self._write_status(slug, status)
            result.clear()
            result.update(status)

        self.transact(f'{slug}: new session from recording {recording_id}', change)
        return result

    def move_session(self, slug: str, sid: str, target: str, reason: str, lock: bool = True) -> str:
        """Move a session to another campaign under the next free number there. Returns the new id.
        A session that already has a draft is redrafted for its new campaign."""
        result = {}

        def change():
            status = self.status(slug, sid)
            index = self.index(target)
            number = max([e.get('number') or 0 for e in index] or [0]) + 1
            new_sid = f'session-{number:04d}'
            src = self.file(self.session_dir(slug, sid))
            dst = self.file(self.session_dir(target, new_sid))
            shutil.copytree(src, dst)
            if status.get('title') in (None, '', f"Session {status.get('number')}"):
                status['title'] = f'Session {number}'
            status.update(id=new_sid, campaign=target, number=number, moveTo=None, campaignLocked=lock,
                          campaignReason=reason, book=self.campaign(target).get('currentBook'))
            if status.get('stage') in ('review', 'redraft', 'drafting', 'error') and ((dst / 'segments.json').exists() or (dst / 'outline.md').exists()):
                status.update(stage='drafting', error=None, attempts=0, retryAfter=None, retry=False)
            elif status.get('stage') == 'error':
                status.update(retry=True)
            status.setdefault('history', []).append({'stage': 'moved', 'at': now_iso(), 'from': f'{slug}/{sid}'})
            self._write_status(target, status)
            shutil.rmtree(src, ignore_errors=True)
            self.write_json(f'campaigns/{slug}/index.json', [e for e in self.index(slug) if e['id'] != sid])
            result['sid'] = new_sid

        self.transact(f'move {slug}/{sid} to {target}', change)
        return result['sid']

    def delete_session(self, slug: str, sid: str, reason: str) -> None:
        def change():
            shutil.rmtree(self.file(self.session_dir(slug, sid)), ignore_errors=True)
            index = [e for e in self.index(slug) if e['id'] != sid]
            self.write_json(f'campaigns/{slug}/index.json', index)

        self.transact(f'{slug}: remove {sid} ({reason})', change)

    def add_unknown_cast(self, slug: str, users: list[dict]) -> None:
        """Append Discord users we haven't seen before so they show up in the UI to be named."""
        cast = self.cast(slug)
        known_ids = {str(c.get('discordId') or '') for c in cast}
        known_names = {(c.get('discordName') or '').lower() for c in cast}
        changed = False
        for u in users:
            if str(u['id']) in known_ids:
                continue
            if u['username'].lower() in known_names:
                for c in cast:
                    if (c.get('discordName') or '').lower() == u['username'].lower() and not c.get('discordId'):
                        c['discordId'] = str(u['id'])
                        changed = True
                continue
            cast.append({'discordId': str(u['id']), 'discordName': u['username'],
                         'displayName': u.get('globalName') or u['username'],
                         'player': '', 'character': '', 'role': 'player', 'notes': ''})
            changed = True
        if changed:
            self.write_json(f'campaigns/{slug}/cast.json', cast)
