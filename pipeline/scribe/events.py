"""Reads the Discord server's scheduled events with the Craig bot's token, so a recording can be
matched to the event it belongs to ("OOTA Session", "Eversong 2 — Session 4", ...)."""
import logging
from datetime import datetime, timedelta
from pathlib import Path

import requests

log = logging.getLogger(__name__)


def bot_token_from_craig(craig_dir: Path) -> str:
    env = craig_dir / 'docker.env'
    if not env.exists():
        return ''
    for line in env.read_text(encoding='utf-8').splitlines():
        if line.strip().startswith('BOT_TOKEN='):
            return line.split('=', 1)[1].strip().strip('"\'')
    return ''


def event_for_recording(token: str, guild_id: str, channel_id: str, started: datetime) -> dict | None:
    """The scheduled event that's running (or about to) when the recording starts, if any."""
    if not token or not guild_id:
        return None
    try:
        r = requests.get(f'https://discord.com/api/v10/guilds/{guild_id}/scheduled-events',
                         headers={'Authorization': f'Bot {token}'}, timeout=20)
    except requests.RequestException as e:
        log.warning('Could not read Discord events: %s', e)
        return None
    if r.status_code != 200:
        log.warning('Could not read Discord events (%s): %s', r.status_code, r.text[:200])
        return None
    best, best_gap = None, None
    for ev in r.json():
        start = datetime.fromisoformat(ev['scheduled_start_time'].replace('Z', '+00:00'))
        live = ev.get('status') == 2
        gap = abs((start - started).total_seconds())
        if not live and not (start - timedelta(hours=1) <= started <= start + timedelta(hours=3)):
            continue
        score = (0 if live else 1, 0 if str(ev.get('channel_id')) == str(channel_id) else 1, gap)
        if best is None or score < best_gap:
            best, best_gap = ev, score
    if best:
        return {'name': best.get('name') or '', 'description': best.get('description') or '',
                'start': best['scheduled_start_time']}
    return None


def send_dms(token: str, user_ids: list[str], content: str) -> bool:
    """Direct-message each user from the bot. True if at least one message went through (or there
    was nobody to tell), False if Discord couldn't be reached, so the caller can try again."""
    if not token or not user_ids:
        log.info('No bot token or no reviewers; skipping direct messages')
        return True
    headers = {'Authorization': f'Bot {token}', 'User-Agent': 'DiscordBot (https://github.com, 1.0) session-scribe'}
    sent = False
    for uid in user_ids:
        try:
            ch = requests.post('https://discord.com/api/v10/users/@me/channels', headers=headers,
                               json={'recipient_id': uid}, timeout=20)
            ch.raise_for_status()
            r = requests.post(f"https://discord.com/api/v10/channels/{ch.json()['id']}/messages",
                              headers=headers, json={'content': content, 'allowed_mentions': {'parse': []}},
                              timeout=20)
            r.raise_for_status()
            sent = True
        except requests.RequestException as e:
            log.warning('Could not message %s: %s', uid, e)
    return sent
