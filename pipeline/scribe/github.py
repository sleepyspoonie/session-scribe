"""Holds a session's audio in an unpublished (draft) release of the private data repo while
GitHub transcribes it. Draft releases are only visible to people with access to the repo, and
the release is deleted once the transcript is done."""
import os
import re
import subprocess
from pathlib import Path

import requests

API = 'https://api.github.com'


def repo_from_url(url: str) -> str:
    """'https://github.com/owner/name.git' -> 'owner/name'"""
    m = re.search(r'github\.com[:/]+([^/]+/[^/]+?)(?:\.git)?/?$', url)
    if not m:
        raise ValueError(f'Not a GitHub repo URL: {url}')
    return m.group(1)


def token_from_git() -> str:
    """The GitHub sign-in that git already uses on this computer (from the first push in setup)."""
    if os.environ.get('GITHUB_TOKEN'):
        return os.environ['GITHUB_TOKEN']
    result = subprocess.run(['git', 'credential', 'fill'], input='protocol=https\nhost=github.com\n\n',
                            capture_output=True, text=True, env=dict(os.environ, GIT_TERMINAL_PROMPT='0'))
    for line in result.stdout.splitlines():
        if line.startswith('password='):
            return line.split('=', 1)[1]
    raise RuntimeError('No GitHub sign-in found for git. Push to the data repo once by hand to sign in.')


class Releases:
    def __init__(self, repo: str, token: str):
        self.repo = repo
        self.s = requests.Session()
        self.s.headers.update({'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
                               'X-GitHub-Api-Version': '2022-11-28'})

    def _ok(self, r: requests.Response) -> requests.Response:
        if r.status_code >= 400:
            raise RuntimeError(f'GitHub said {r.status_code}: {r.text[:300]}')
        return r

    def create(self, name: str) -> int:
        r = self._ok(self.s.post(f'{API}/repos/{self.repo}/releases', timeout=60, json={
            'tag_name': name, 'name': name, 'draft': True,
            'body': 'Session audio waiting to be transcribed. Deleted automatically when done.'}))
        return r.json()['id']

    def assets(self, release_id: int) -> dict[str, int]:
        out, page = {}, 1
        while True:
            r = self._ok(self.s.get(f'{API}/repos/{self.repo}/releases/{release_id}/assets',
                                    params={'per_page': 100, 'page': page}, timeout=60))
            batch = r.json()
            out.update({a['name']: a['id'] for a in batch})
            if len(batch) < 100:
                return out
            page += 1

    def upload(self, release_id: int, path: Path, name: str) -> None:
        with open(path, 'rb') as f:
            self._ok(self.s.post(f'https://uploads.github.com/repos/{self.repo}/releases/{release_id}/assets',
                                 params={'name': name}, data=f, timeout=600,
                                 headers={'Content-Type': 'application/octet-stream'}))

    def download(self, asset_id: int, dest: Path) -> None:
        with self.s.get(f'{API}/repos/{self.repo}/releases/assets/{asset_id}', stream=True, timeout=600,
                        headers={'Accept': 'application/octet-stream'}) as r:
            self._ok(r)
            with open(dest, 'wb') as f:
                for block in r.iter_content(1 << 20):
                    f.write(block)

    def delete(self, release_id: int) -> None:
        r = self.s.delete(f'{API}/repos/{self.repo}/releases/{release_id}', timeout=60)
        if r.status_code not in (204, 404):
            self._ok(r)
