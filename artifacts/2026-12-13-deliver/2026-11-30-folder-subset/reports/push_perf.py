"""Push the performance branch by exact GitHub tree objects, without credentials in output."""
from __future__ import annotations
import base64, json, subprocess, urllib.parse, urllib.request, urllib.error
from pathlib import Path

ROOT = Path('/home/admin/NS/pulses_easier')
OUT = Path('/home/admin/NS/deliver/2026-11-30-folder-subset/reports/branch.json')
BRANCH = 'perf/folder-subset-hash-2026-11-30'
REPO = '456123739/pulses-easier-updates'
PARENT = '0c112f24f84e32f2e7ee6ef2e45335695457bd1d'

def git(*args: str) -> str:
    return subprocess.check_output(['git', *args], cwd=ROOT, text=True).strip()

remote = git('remote', 'get-url', 'ghd')
token = urllib.parse.unquote(urllib.parse.urlsplit(remote).password or '')
if not token:
    token = subprocess.check_output(['gh', 'auth', 'token'], text=True).strip()

def api(path: str, payload=None, method='GET'):
    req = urllib.request.Request(
        'https://api.github.com/repos/' + REPO + path,
        data=None if payload is None else json.dumps(payload).encode(),
        method=method,
        headers={'Authorization': 'Bearer ' + token,
                 'Accept': 'application/vnd.github+json',
                 'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=45) as r:
        return None if r.status == 204 else json.load(r)

head = git('rev-parse', 'HEAD')
local_tree = git('rev-parse', head + '^{tree}')
parent_tree = api('/git/commits/' + PARENT)['tree']['sha']
if parent_tree == local_tree:
    commit = PARENT
else:
    tree = []
    entries = subprocess.check_output(['git', 'ls-tree', '-rz', head], cwd=ROOT).split(b'\0')
    for line in entries:
        if not line:
            continue
        meta, raw_path = line.split(b'\t', 1)
        mode, typ, sha = meta.decode('ascii').split()
        if typ != 'blob':
            raise RuntimeError('unexpected tree entry: ' + typ)
        tree.append({'path': raw_path.decode('utf-8'), 'mode': mode,
                     'type': 'blob', 'sha': sha})
    existing = {x['sha'] for x in api('/git/trees/' + parent_tree + '?recursive=1')['tree']
                if x['type'] == 'blob'}
    for entry in tree:
        if entry['sha'] in existing:
            continue
        content = subprocess.check_output(['git', 'cat-file', 'blob', entry['sha']], cwd=ROOT)
        uploaded = api('/git/blobs', {'content': base64.b64encode(content).decode(),
                                      'encoding': 'base64'}, 'POST')
        if uploaded['sha'] != entry['sha']:
            raise RuntimeError('blob mismatch: ' + entry['path'])
        existing.add(entry['sha'])
    new_tree = api('/git/trees', {'tree': tree}, 'POST')
    if new_tree['sha'] != local_tree:
        raise RuntimeError('remote/local tree mismatch')
    created = api('/git/commits', {
        'message': git('show', '-s', '--format=%B', 'HEAD'),
        'tree': local_tree, 'parents': [PARENT]}, 'POST')
    commit = created['sha']
    try:
        api('/git/refs', {'ref': 'refs/heads/' + BRANCH, 'sha': commit}, 'POST')
    except urllib.error.HTTPError as exc:
        if exc.code != 422:
            raise
        api('/git/refs/heads/' + BRANCH, {'sha': commit, 'force': False}, 'PATCH')
result = {'branch': BRANCH, 'local_commit': head, 'remote_commit': commit,
          'tree': local_tree, 'tree_identical': True}
OUT.write_text(json.dumps(result, indent=2), encoding='utf-8')
print(json.dumps(result), flush=True)
