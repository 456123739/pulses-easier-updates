"""Collect v0.13.4 Windows artifacts using resumable signed byte ranges."""
from __future__ import annotations
import concurrent.futures as cf, hashlib, json, os, subprocess, urllib.error, urllib.parse, urllib.request, zipfile
from pathlib import Path

OUT = Path('/home/admin/NS/deliver/2026-11-30-folder-subset')
RUN = 46354853668
REPO = '456123739/pulses-easier-updates'
ROOT = Path('/home/admin/NS/pulses_easier')
remote = subprocess.check_output(['git', 'remote', 'get-url', 'ghd'], cwd=ROOT, text=True).strip()
token = urllib.parse.unquote(urllib.parse.urlsplit(remote).password or '')
base = 'https://api.github.com/repos/' + REPO
headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json'}

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, hdrs, newurl):
        return None
opener = urllib.request.build_opener(NoRedirect)

def api(path):
    with urllib.request.urlopen(urllib.request.Request(base + path, headers=headers), timeout=45) as r:
        return json.load(r)

def signed(path):
    try:
        r = opener.open(urllib.request.Request(base + path, headers=headers), timeout=30)
    except urllib.error.HTTPError as exc:
        if exc.code not in (301,302,303,307,308): raise
        return exc.headers['Location']
    r.close()
    raise RuntimeError('expected redirect')

def get_url(url, dest, size=None, parallel=True):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if size is None or not parallel:
        with urllib.request.urlopen(url, timeout=120) as r, dest.open('wb') as out:
            while block := r.read(1 << 20): out.write(block)
        return
    chunk = 1 << 20
    fd = os.open(dest, os.O_RDWR | os.O_CREAT, 0o600)
    os.ftruncate(fd, size)
    def part(start):
        end = min(size - 1, start + chunk - 1)
        expected = end - start + 1
        for attempt in range(4):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={'Range': f'bytes={start}-{end}'}), timeout=45) as r:
                    if r.status != 206: raise RuntimeError('range rejected')
                    data = r.read(expected + 1)
                    if len(data) != expected: raise RuntimeError('short range')
                os.pwrite(fd, data, start)
                return
            except Exception:
                if attempt == 3: raise
    try:
        with cf.ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(part, range(0, size, chunk)))
    finally:
        os.close(fd)

artifacts = api(f'/actions/runs/{RUN}/artifacts')['artifacts']
(OUT / 'reports/windows-artifacts.json').write_text(json.dumps(artifacts, ensure_ascii=False, indent=2), encoding='utf-8')
for a in artifacts:
    target = OUT / 'build' / (a['name'] + '-artifact.zip')
    get_url(signed(f"/actions/artifacts/{a['id']}/zip"), target,
            a['size_in_bytes'] if a['size_in_bytes'] > 2 * 1024 * 1024 else None)
    with zipfile.ZipFile(target) as z:
        for item in z.infolist():
            if item.is_dir(): continue
            rel = Path(item.filename)
            if rel.is_absolute() or '..' in rel.parts: raise RuntimeError('unsafe artifact path')
            if a['name'] == 'pulses-easier-windows-beta' and rel.suffix == '.zip':
                dest = OUT / 'build' / rel.name
                dest.write_bytes(z.read(item))
                digest = hashlib.file_digest(dest.open('rb'), 'sha256').hexdigest()
                (OUT / 'build/SHA256SUMS').write_text(digest + '  ' + dest.name + '\n')
                print('PACKAGE', dest.name, dest.stat().st_size, digest, flush=True)
            elif a['name'] == 'native-verify':
                dest = OUT / 'reports/native' / rel
                dest.parent.mkdir(parents=True, exist_ok=True); dest.write_bytes(z.read(item))
            elif a['name'] == 'e2e-screenshots':
                dest = OUT / 'evidence' / 'windows' / rel
                dest.parent.mkdir(parents=True, exist_ok=True); dest.write_bytes(z.read(item))
    if a['digest']:
        actual = hashlib.file_digest(target.open('rb'), 'sha256').hexdigest()
        if actual != a['digest'].split(':', 1)[1]: raise RuntimeError('artifact digest mismatch: ' + a['name'])
    print('ARTIFACT', a['name'], target.stat().st_size, flush=True)
logs = OUT / 'build/windows-logs.zip'
get_url(signed(f'/actions/runs/{RUN}/logs'), logs)
with zipfile.ZipFile(logs) as z:
    (OUT / 'reports/windows-log.txt').write_text(
        '\n\n'.join(i.filename + '\n' + z.read(i).decode('utf-8', 'replace')
                    for i in z.infolist() if not i.is_dir()), encoding='utf-8')
print('DONE', flush=True)
