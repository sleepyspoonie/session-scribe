"""Steps used both on the laptop and in the GitHub Action: writing the draft, settling the
campaign from the transcript, Whisper name hints, and error bookkeeping."""
import json
import logging
import time
import traceback
from typing import Callable

from .datarepo import DataRepo, now_iso
from .synopsis import Writer
from .transcribe import whisper_prompt
from .transcript import render

log = logging.getLogger('scribe')
MAX_ATTEMPTS = 3
UNSETTLED = ("it's the default campaign for now. Once the transcript is done, the script checks "
             "which campaign's character and place names come up")
# Stages GitHub takes care of once the audio is uploaded.
CLOUD_STAGES = ('transcribing', 'drafting', 'redraft')


def fail(repo: DataRepo, slug: str, sid: str, stage: str, err: Exception) -> None:
    log.error('%s/%s failed during %s:\n%s', slug, sid, stage, traceback.format_exc())
    st = repo.status(slug, sid)
    attempts = int(st.get('attempts') or 0) + 1
    message = f'{type(err).__name__}: {err}'[:1000]
    if attempts >= MAX_ATTEMPTS:
        repo.update_status(slug, sid, f'{slug}: {sid} failed during {stage}',
                           {'stage': 'error', 'failedStage': stage, 'error': message,
                            'attempts': attempts, 'retryAfter': None})
    else:
        repo.update_status(slug, sid, f'{slug}: {sid} hit a problem during {stage}, will retry',
                           {'error': message, 'attempts': attempts,
                            'retryAfter': time.time() + 15 * 60 * attempts})


def reset_for_retry(repo: DataRepo, slug: str, sid: str, st: dict) -> dict:
    log.info('%s/%s: retry requested', slug, sid)
    return repo.update_status(slug, sid, f'{slug}: retry {sid}',
                              {'stage': st.get('failedStage') or 'exporting', 'retry': False,
                               'attempts': 0, 'error': None, 'retryAfter': None})


def whisper_hint(repo: DataRepo, slug: str, locked: bool) -> str:
    """Names to help Whisper spell things. Until the campaign is settled, mix every running campaign's."""
    slugs = [slug] if locked else repo.active_campaigns()
    cast = [c for s in slugs for c in repo.cast(s)]
    glossaries = [sorted(repo.glossary(s), key=lambda g: -(g.get('mentions') or 0)) for s in slugs]
    if len(glossaries) > 1:
        mixed = [g for group in zip(*glossaries) for g in group]
        longest = max(glossaries, key=len)
        mixed += longest[min(len(g) for g in glossaries):]
    else:
        mixed = glossaries[0] if glossaries else []
    return whisper_prompt(cast, [dict(g, mentions=0) for g in mixed])


def decide_by_names(repo: DataRepo, slug: str, sid: str, segments: list[dict],
                    move: Callable[[str, str, str, str], None]) -> bool:
    """For a session the usual checks couldn't place: see whose names the table actually said.
    Returns True if the session moved (the caller should stop here)."""
    hits = repo.campaign_name_hits(' '.join(s['text'] for s in segments))
    ranked = sorted(hits.items(), key=lambda kv: -sum(kv[1].values()))
    top, top_hits = ranked[0]
    runner_up = sum(ranked[1][1].values()) if len(ranked) > 1 else 0
    total = sum(top_hits.values())
    if total >= 3 and total >= 2 * runner_up:
        names = ', '.join(n for n, _ in top_hits.most_common(3))
        reason = f'the transcript mentions {names}'
        if top != slug:
            move(slug, sid, top, reason)
            return True
        repo.update_status(slug, sid, f'{slug}: {sid} campaign settled',
                           {'campaignLocked': True, 'campaignReason': reason})
        return False
    repo.update_status(slug, sid, f'{slug}: {sid} campaign settled',
                       {'campaignLocked': True,
                        'campaignReason': "it's the default campaign and the transcript didn't clearly point anywhere else"})
    return False


def draft(repo: DataRepo, writer: Writer, slug: str, st: dict, redraft: bool = False) -> None:
    sid = st['id']
    sdir = repo.session_dir(slug, sid)
    if st.get('source') == 'outline':
        return draft_from_outline(repo, writer, slug, st, redraft)
    segments = repo.read_json(f'{sdir}/segments.json', [])
    if not segments:
        raise RuntimeError('No transcript found for this session')
    text = render(segments, repo.cast(slug))
    table_notes = repo.read_text(f'{sdir}/table_notes.txt')
    feedback = st.get('feedback') if redraft else None
    previous = repo.read_text(f'{sdir}/synopsis.md') if redraft else None
    old_notes = None
    if redraft and text == repo.read_text(f'{sdir}/transcript.md'):
        # Same transcript as last time, so the notes still hold. If the cast changed, the speaker
        # labels changed too, and Claude takes fresh notes.
        old_notes = repo.read_text(f'{sdir}/notes.md') or None

    notes, synopsis = writer.write(repo, slug, st['number'], text, table_notes,
                                   feedback=feedback, draft=previous, notes=old_notes)
    files = {'transcript.md': text, 'notes.md': notes, 'synopsis.md': synopsis}
    if redraft and previous:
        versions = repo.read_json(f'{sdir}/drafts.json', [])
        versions.append({'at': now_iso(), 'feedback': feedback, 'text': previous})
        files['drafts.json'] = json.dumps(versions, indent=1, ensure_ascii=False)
    repo.update_status(slug, sid, f'{slug}: {sid} draft ready for review',
                       {'stage': 'review', 'attempts': 0, 'error': None, 'retryAfter': None,
                        'feedback': None, 'draftedAt': now_iso(), 'words': len(synopsis.split())},
                       files=files)
    log.info('%s/%s: draft ready (%d words)', slug, sid, len(synopsis.split()))


def draft_from_outline(repo: DataRepo, writer: Writer, slug: str, st: dict, redraft: bool = False) -> None:
    """A session entered by hand on the web page as an outline, with no recording."""
    sid = st['id']
    sdir = repo.session_dir(slug, sid)
    outline = repo.read_text(f'{sdir}/outline.md')
    if not outline.strip():
        raise RuntimeError('The outline for this session is empty')
    feedback = st.get('feedback') if redraft else None
    previous = repo.read_text(f'{sdir}/synopsis.md') if redraft else None
    synopsis = writer.write_from_outline(repo, slug, st['number'], outline, feedback=feedback, draft=previous)
    files = {'synopsis.md': synopsis}
    if redraft and previous:
        versions = repo.read_json(f'{sdir}/drafts.json', [])
        versions.append({'at': now_iso(), 'feedback': feedback, 'text': previous})
        files['drafts.json'] = json.dumps(versions, indent=1, ensure_ascii=False)
    repo.update_status(slug, sid, f'{slug}: {sid} draft ready for review',
                       {'stage': 'review', 'attempts': 0, 'error': None, 'retryAfter': None,
                        'feedback': None, 'draftedAt': now_iso(), 'words': len(synopsis.split())},
                       files=files)
    log.info('%s/%s: draft from outline ready (%d words)', slug, sid, len(synopsis.split()))
