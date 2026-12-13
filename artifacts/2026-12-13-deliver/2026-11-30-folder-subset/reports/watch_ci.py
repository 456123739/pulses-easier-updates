import json, subprocess, time, urllib.parse, urllib.request
from pathlib import Path
OUT = Path('/home/admin/NS/deliver/2026-11-30-folder-subset')
ROOT = Path('/home/admin/NS/pulses_easier')
remote = subprocess.check_output(['git', 'remote', 'get-url', 'ghd'], cwd=ROOT, text=True).strip()
token = urllib.parse.unquote(urllib.parse.urlsplit(remote).password or '')
base = 'https://api.github.com/repos/456123739/pulses-easier-updates'
h = {'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json'}
run_id = 46354853668
last = None
for _ in range(100):
    def get(path):
        with urllib.request.urlopen(urllib.request.Request(base + path, headers=h), timeout=30) as r:
            return json.load(r)
    run = get('/actions/runs/%d' % run_id)
    jobs = get('/actions/runs/%d/jobs' % run_id)['jobs']
    status = {'id': run['id'], 'head_sha': run['head_sha'], 'status': run['status'],
              'conclusion': run['conclusion'], 'url': run['html_url'],
              'jobs': [{'name': j['name'], 'status': j['status'],
                        'conclusion': j['conclusion'],
                        'steps': [{k: s.get(k) for k in ('name', 'status', 'conclusion')}
                                  for s in j.get('steps', [])]} for j in jobs]}
    (OUT / 'reports/windows-status.json').write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding='utf-8')
    brief = (status['status'], status['conclusion'])
    if brief != last:
        print(json.dumps(status, ensure_ascii=False), flush=True)
        last = brief
    if status['status'] == 'completed':
        print('CI_COMPLETED', status['conclusion'], flush=True)
        break
    time.sleep(40)
else:
    raise SystemExit('CI did not complete')
