"""Turns per-speaker segments into one readable, time-ordered transcript using the cast list."""


def speaker_label(user: dict, cast: list[dict]) -> str:
    match = None
    for c in cast:
        if c.get('discordId') and str(c['discordId']) == str(user.get('id')):
            match = c
            break
    if not match:
        for c in cast:
            if c.get('discordName') and c['discordName'].lower() == (user.get('username') or '').lower():
                match = c
                break
    fallback = user.get('globalName') or user.get('username') or 'Unknown'
    if not match:
        return fallback
    player = match.get('player') or match.get('displayName') or fallback
    if (match.get('role') or '').lower() == 'dm':
        return f'DM ({player})'
    if match.get('character'):
        return f"{match['character']} ({player})"
    return player


def clock(seconds: float) -> str:
    s = int(seconds)
    return f'{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}'


def render(segments: list[dict], cast: list[dict]) -> str:
    """segments: [{'t': session seconds, 'end': ..., 'user': {...}, 'text': ...}]"""
    lines = []
    last_label, last_end = None, -1e9
    for seg in sorted(segments, key=lambda s: s['t']):
        label = speaker_label(seg['user'], cast)
        if lines and label == last_label and seg['t'] - last_end < 4 and len(lines[-1]) < 700:
            lines[-1] += ' ' + seg['text']
        else:
            lines.append(f"[{clock(seg['t'])}] {label}: {seg['text']}")
        last_label, last_end = label, seg.get('end', seg['t'])
    return '\n'.join(lines) + '\n'
