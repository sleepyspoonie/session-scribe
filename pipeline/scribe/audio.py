"""Finds the parts of each speaker's track where they're talking, and packs just those parts
into small files for transcription, remembering where each piece came from so timestamps
can be mapped back to the session clock.

Craig fills the gaps between someone's speech with true silence, so a simple loudness
threshold finds speech reliably, and cutting the silence keeps us well inside free-tier limits.
"""
import json
import subprocess
from pathlib import Path

SR = 16000
FRAME = 320  # 20 ms
GAP_SECONDS = 0.4  # silence inserted between pieces inside a chunk


def _decode(path: Path, quiet: bool = False):
    return subprocess.Popen(['ffmpeg', '-nostdin', '-v', 'error', '-i', str(path), '-ac', '1', '-ar', str(SR),
                             '-f', 's16le', '-'], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL if quiet else None)


def speech_intervals(path: Path, threshold_db: float = -48.0, pad: float = 0.25,
                     merge_gap: float = 1.2, min_len: float = 0.35) -> list[tuple[float, float]]:
    """Return [(start, end)] in seconds where the track has speech."""
    import numpy as np
    proc = _decode(path)
    active = []
    leftover = b''
    block_bytes = FRAME * 2 * 500  # 10 s
    while True:
        data = proc.stdout.read(block_bytes)
        if not data:
            break
        data = leftover + data
        usable = len(data) - len(data) % (FRAME * 2)
        leftover = data[usable:]
        samples = np.frombuffer(data[:usable], dtype=np.int16).astype(np.float32) / 32768.0
        frames = samples.reshape(-1, FRAME)
        rms = np.sqrt(np.mean(frames ** 2, axis=1) + 1e-12)
        active.append(20 * np.log10(rms) > threshold_db)
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f'ffmpeg could not read {path.name}')
    if not active:
        return []
    flags = np.concatenate(active)
    frame_s = FRAME / SR
    intervals = []
    start = None
    for i, on in enumerate(flags):
        if on and start is None:
            start = i
        elif not on and start is not None:
            intervals.append([start * frame_s, i * frame_s])
            start = None
    if start is not None:
        intervals.append([start * frame_s, len(flags) * frame_s])

    total = len(flags) * frame_s
    merged = []
    for s, e in intervals:
        s, e = max(0.0, s - pad), min(total, e + pad)
        if merged and s - merged[-1][1] <= merge_gap:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(round(s, 3), round(e, 3)) for s, e in merged if e - s >= min_len]


def plan_chunks(intervals: list[tuple[float, float]], max_seconds: float = 600.0) -> list[list[dict]]:
    """Group speech intervals into chunks of at most `max_seconds` of audio each.
    Each piece: {'orig': start in the track, 'dur': length, 'at': start within the chunk}."""
    chunks, cur, cur_len = [], [], 0.0
    for s, e in intervals:
        while e - s > 0:
            room = max_seconds - cur_len
            if room < 5 and cur:
                chunks.append(cur)
                cur, cur_len = [], 0.0
                room = max_seconds
            dur = min(e - s, room)
            cur.append({'orig': round(s, 3), 'dur': round(dur, 3), 'at': round(cur_len, 3)})
            cur_len += dur + GAP_SECONDS
            s += dur
    if cur:
        chunks.append(cur)
    return chunks


def write_chunks(path: Path, chunks: list[list[dict]], out_dir: Path) -> list[Path]:
    """Decode the track once and write each chunk as a small 16 kHz mono MP3 (about 3.5 MB per
    10 minutes, plenty for speech-to-text and quick to upload)."""
    import numpy as np
    out_dir.mkdir(parents=True, exist_ok=True)
    pieces = [(ci, p) for ci, chunk in enumerate(chunks) for p in chunk]
    buffers = [[] for _ in chunks]
    gap = np.zeros(int(GAP_SECONDS * SR), dtype=np.int16)

    proc = _decode(path, quiet=True)  # we may stop reading early, which ffmpeg complains about
    pos = 0  # samples read so far
    pi = 0
    block_samples = SR * 30
    while pi < len(pieces):
        data = proc.stdout.read(block_samples * 2)
        if not data:
            break
        block = np.frombuffer(data[: len(data) - len(data) % 2], dtype=np.int16)
        b_start, b_end = pos, pos + len(block)
        while pi < len(pieces):
            ci, p = pieces[pi]
            s = int(round(p['orig'] * SR))
            e = s + int(round(p['dur'] * SR))
            if s >= b_end:
                break
            lo, hi = max(s, b_start), min(e, b_end)
            if hi > lo:
                buffers[ci].append(block[lo - b_start: hi - b_start].copy())
            if e <= b_end:
                buffers[ci].append(gap)
                pi += 1
            else:
                break
        pos = b_end
    proc.kill()
    proc.wait()
    proc.stdout.close()

    files = []
    for ci, parts in enumerate(buffers):
        out = out_dir / f'chunk-{ci:03d}.mp3'
        audio = np.concatenate(parts) if parts else np.zeros(SR, dtype=np.int16)
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-f', 's16le', '-ar', str(SR), '-ac', '1',
                        '-i', '-', '-c:a', 'libmp3lame', '-b:a', '48k', str(out)], input=audio.tobytes(), check=True)
        (out_dir / f'chunk-{ci:03d}.json').write_text(json.dumps(chunks[ci]))
        files.append(out)
    return files


def to_track_time(t: float, pieces: list[dict]) -> float | None:
    """Map a time inside a chunk back to the original track. None if it lands in an inserted gap."""
    for p in pieces:
        if p['at'] <= t < p['at'] + p['dur'] + GAP_SECONDS:
            return p['orig'] + min(t - p['at'], p['dur'])
    if pieces and t >= pieces[-1]['at']:
        p = pieces[-1]
        return p['orig'] + min(t - p['at'], p['dur'])
    return None
