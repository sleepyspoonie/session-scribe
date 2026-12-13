"""Speech-to-text through any OpenAI-style transcription API (Groq by default).

Free tiers have hourly limits, so this waits and retries when told to slow down. Every chunk's
result is cached on disk, so a restart picks up where it stopped.
"""
import json
import logging
import re
import time
from pathlib import Path
from typing import Callable

import requests

from . import audio

log = logging.getLogger(__name__)

# Lines Whisper tends to invent over silence or noise.
HALLUCINATIONS = re.compile(
    r"^(thank you\.?|thanks for watching!?|thank you for watching\.?|you\.?|bye\.?|please subscribe.*|"
    r"subtitles by .*|transcribed by .*|\.+|♪+)$", re.I)


class RateLimited(Exception):
    """The service asked us to wait longer than we're willing to (the cloud run stops here and
    picks up on its next hourly run)."""

    def __init__(self, wait: int):
        super().__init__(f'rate limited for {wait} s')
        self.wait = wait


class Transcriber:
    def __init__(self, base_url: str, api_key: str, model: str, max_wait: int | None = None):
        self.url = f'{base_url}/audio/transcriptions'
        self.api_key = api_key
        self.model = model
        self.max_wait = max_wait

    def _request(self, path: Path, prompt: str) -> dict:
        failures = 0
        while True:
            try:
                with open(path, 'rb') as f:
                    r = requests.post(
                        self.url,
                        headers={'Authorization': f'Bearer {self.api_key}'} if self.api_key else {},
                        files={'file': (path.name, f, 'audio/mpeg' if path.suffix == '.mp3' else 'audio/flac')},
                        data={'model': self.model, 'response_format': 'verbose_json', 'language': 'en',
                              'temperature': '0', 'prompt': prompt},
                        timeout=600,
                    )
            except requests.RequestException as e:
                failures += 1
                if failures > 6:
                    raise
                log.warning('Transcription request failed (%s), retrying', e)
                time.sleep(min(600, 30 * failures))
                continue
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429:
                wait = _retry_after(r)
                if self.max_wait is not None and wait > self.max_wait:
                    raise RateLimited(wait)
                log.info('Transcription rate limit reached, waiting %d s', wait)
                time.sleep(wait)
                continue
            if r.status_code >= 500:
                failures += 1
                if failures > 6:
                    r.raise_for_status()
                time.sleep(min(600, 30 * failures))
                continue
            raise RuntimeError(f'Transcription failed ({r.status_code}): {r.text[:300]}')

    def transcribe_track(self, track_dir: Path, chunk_files: list[Path], prompt: str,
                         progress: Callable[[], None] = lambda: None) -> list[dict]:
        """Transcribe every chunk of one track; return segments in track time."""
        segments = []
        for chunk in chunk_files:
            cache = chunk.with_suffix('.result.json')
            if cache.exists():
                result = json.loads(cache.read_text(encoding='utf-8'))
            else:
                result = self._request(chunk, prompt)
                cache.write_text(json.dumps(result), encoding='utf-8')
                progress()
            pieces = json.loads(chunk.with_suffix('.json').read_text())
            segments += map_segments(result, pieces)
        return segments

    def transcribe_chunk(self, path: Path, prompt: str) -> dict:
        return self._request(path, prompt)


def map_segments(result: dict, pieces: list[dict]) -> list[dict]:
    """Turn one chunk's transcription into segments on the track's own clock, dropping the
    lines Whisper invents over silence."""
    segments = []
    for seg in result.get('segments') or []:
        text = (seg.get('text') or '').strip()
        if not text or HALLUCINATIONS.match(text):
            continue
        if seg.get('no_speech_prob', 0) > 0.7 and seg.get('avg_logprob', 0) < -0.8:
            continue
        start = audio.to_track_time(float(seg['start']), pieces)
        if start is None:
            continue
        end = audio.to_track_time(max(float(seg['start']), float(seg['end']) - 0.01), pieces) or start
        segments.append({'start': round(start, 2), 'end': round(max(end, start), 2), 'text': text})
    return segments


def _retry_after(r: requests.Response) -> int:
    header = r.headers.get('retry-after')
    if header:
        try:
            return max(5, int(float(header)) + 2)
        except ValueError:
            pass
    m = re.search(r'try again in (?:(\d+)m)?(?:([\d.]+)s)?', r.text)
    if m and (m.group(1) or m.group(2)):
        return int(int(m.group(1) or 0) * 60 + float(m.group(2) or 0)) + 2
    return 120


def whisper_prompt(cast: list[dict], glossary: list[dict], limit: int = 450) -> str:
    """Whisper accepts a short prompt; feeding it names helps it spell them right."""
    names = [c['character'] for c in cast if c.get('character')]
    names += [g['term'] for g in sorted(glossary, key=lambda g: -(g.get('mentions') or 0))]
    out, seen = [], set()
    for n in names:
        if n.lower() in seen:
            continue
        seen.add(n.lower())
        candidate = ', '.join(out + [n])
        if len(candidate) > limit:
            break
        out.append(n)
    return 'A D&D session. Names: ' + ', '.join(out) + '.' if out else 'A D&D session.'
