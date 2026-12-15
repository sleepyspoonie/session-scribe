"""Start Session Scribe: python run.py

  --include-existing   On the very first run, also process Craig recordings that already exist
                       (normally they're skipped so old recordings don't turn into sessions).
"""
import argparse
import sys

from scribe.config import load
from scribe.main import Scribe

parser = argparse.ArgumentParser(description='Session Scribe')
parser.add_argument('--include-existing', action='store_true')
args = parser.parse_args()



def hold_single_instance_lock(work_dir):
    """Keep scribe.lock open and locked while running, so a second copy exits instead of
    processing the same recordings twice. The launcher checks the same file."""
    work_dir.mkdir(parents=True, exist_ok=True)
    f = open(work_dir / 'scribe.lock', 'a+')
    try:
        if sys.platform == 'win32':
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print('Session Scribe is already running.')
        sys.exit(0)
    return f


_lock = hold_single_instance_lock(load().work_dir)
scribe = Scribe()
if args.include_existing and scribe.state.fresh:
    scribe.state.init([])
scribe.run()
