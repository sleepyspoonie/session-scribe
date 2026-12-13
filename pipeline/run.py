"""Start Session Scribe: python run.py

  --include-existing   On the very first run, also process Craig recordings that already exist
                       (normally they're skipped so old recordings don't turn into sessions).
"""
import argparse

from scribe.main import Scribe

parser = argparse.ArgumentParser(description='Session Scribe')
parser.add_argument('--include-existing', action='store_true')
args = parser.parse_args()

scribe = Scribe()
if args.include_existing and scribe.state.fresh:
    scribe.state.init([])
scribe.run()
