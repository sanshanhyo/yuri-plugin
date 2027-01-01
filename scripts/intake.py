"""Trusted submission plumbing. A PR head is only read as a Git object store."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def command(*args, data=None):
    return subprocess.run(args, input=data, stdout=subprocess.PIPE, check=True).stdout


def api(path, *, verb='GET', **body):
    args = ['gh', 'api', '--method', verb, f'repos/{repo}/{path}']
    raw = None
    if body:
        raw = json.dumps(body).encode()
        args.extend(['--input', '-'])
    return json.loads(command(*args, data=raw) or b'{}')


def output(key, value):
    require('\n' not in str(value) and '\r' not in str(value), 'Invalid job output')
    with open(os.environ['GITHUB_OUTPUT'], 'a') as f:
        print(f'{key}={value}', file=f)


def parse_issue(body):
    # Issue Forms wrap the source. Only one required field.
    body = body.replace('\r\n', '\n').strip()
    match = re.fullmatch(r'### Lua\n+(`{3,})lua\n(.*)\n\1', body, re.S)
    require(match, 'Use one Lua source block in the submission form.')
    require(not re.search(r'^`{3,}\s*$', match[2], re.M), 'Unexpected code block')
    return match[2].encode('utf-8')


def fetch_pr():
    sha = row['head']['sha']
    require(re.fullmatch('[0-9a-f]{40}', sha), 'Invalid PR reference.')
    command('git', 'fetch', '--no-tags', '--no-recurse-submodules', 'origin', f'refs/pull/{number}/head')
    require(command('git', 'rev-parse', 'FETCH_HEAD').decode().strip() == sha, 'PR changed.')
    return sha


def current():
    fresh = api(('pulls/' if is_pr else 'issues/') + str(number))
    require(fresh['state'] == 'open' and fresh['user']['id'] == author['id'], 'Submission withdrawn.')
    if is_pr:
        require(fresh['head']['sha'] == row['head']['sha'] and fresh['base']['ref'] == 'main', 'PR changed.')
    else:
        require(fresh['body'] == row['body'] and fresh['title'] == row['title'], 'Issue updated.')


def intake():
    require(row['state'] == 'open' and author['type'] == 'User', 'Open personal submissions only.')
    require(event['sender']['id'] == author['id'], 'Only the author can change a submission.')
    if is_pr:
        require(row['head']['repo']['owner']['id'] == author['id'], 'Submit from your own fork.')
        files = api(f'pulls/{number}/files?per_page=2')
        require(len(files) == 1 and files[0]['status'] == 'added'
                and re.fullmatch(r'submissions/[A-Za-z0-9_.-]+\.lua', files[0]['filename']),
                'Only add one file under submissions/.')
        sha = fetch_pr()
        entry = command('git', 'ls-tree', sha, '--', files[0]['filename'])
        require(entry.startswith(b'100644 blob '), 'Expected a regular file.')
        require(entry.split()[2].decode() == files[0]['sha'], 'PR file changed.')
        ref = sha + ':' + files[0]['filename']
        require(int(command('git', 'cat-file', '-s', ref)) <= 65536, 'File too large.')
        data = command('git', 'cat-file', 'blob', ref)
    else:
        require(row['title'].startswith('[Yuri]'), 'Use the submission form.')
        data = parse_issue(row['body'] or '')
        require(len(data) <= 65000, 'Use a single-file PR for a larger submission.')
    require(0 < len(data) <= 65536 and b'\0' not in data, 'Invalid source.')
    data.decode('utf-8')
    current()
    (temp / 'submission.lua').write_bytes(data)
    output('digest', hashlib.sha256(data).hexdigest())
    output('author', author['login'])
    output('owner', author['id'])


def review():
    from datetime import datetime, timedelta, timezone
    intake()
    # A cancelled or rejected submission still counts. A rerun by a maintainer
    # is an explicit retry and is always subject to a fresh full review.
    if os.environ.get("GITHUB_RUN_ATTEMPT") == "1":
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        runs = api(f'actions/workflows/submit.yml/runs?per_page=100&created=%3E%3D{cutoff}')
        recent = [r for r in runs["workflow_runs"] if r["event"] in ("issues", "pull_request_target")]
        if len(recent) > 30 or sum(r["actor"]["id"] == author["id"] for r in recent) > 3:
            output("budget", "deferred")
            return
    output("budget", "ok")


def checks(sha, maintenance=False):
    for name in ('Yuri / registry', 'Yuri / AI review'):
        response = api('check-runs', verb='POST', name=name, head_sha=sha, status='completed',
                       conclusion='success', details_url=run_url,
                       output={'title': 'Maintenance only' if maintenance else 'Approved submission',
                               'summary': ('No new or changed plugin or ownership data.'
                                           if maintenance else 'Checked the exact source and generated index.')})
        require(response['head_sha'] == sha and response['conclusion'] == 'success', 'Missing check.')


def maintenance():
    require(is_pr and row['head']['repo']['id'] == event['repository']['id'], 'Maintainer branch required.')
    require(row['user']['id'] == event['repository']['owner']['id'], 'Maintenance is owner-only.')
    current()
    sha = fetch_pr()
    verify(sha, base, True)
    checks(sha, True)


def verify(sha, previous, manual):
    subprocess.run([sys.executable, 'scripts/verify_registry.py', sha], check=True,
                   env=dict(os.environ, PREVIOUS=previous, MAINTENANCE=str(manual).lower()))


def publish():
    require(os.environ['EXPECTED_DIGEST'] == hashlib.sha256((temp / 'submission.lua').read_bytes()).hexdigest(),
            'Submission changed during review.')
    before = command('git', 'rev-parse', 'HEAD').decode().strip()
    require(command('git', 'merge-base', base, before).decode().strip() == base, 'Base changed.')
    require(not command('git', 'diff', '--name-only', base, before, '--', 'scripts', 'schemas', '.github'),
            'Submission rules changed. Resubmit.')
    review = temp / 'review.json'
    review.write_bytes(base64.b64decode(os.environ['DECISION'], validate=True))
    command('git', 'config', 'user.name', 'github-actions[bot]')
    command('git', 'config', 'user.email', '41898282+github-actions[bot]@users.noreply.github.com')
    env = {k: v for k, v in os.environ.items() if k not in ('GH_TOKEN', 'GITHUB_TOKEN')}
    subprocess.run([sys.executable, 'scripts/workshop.py', 'publish',
                    '--source', str(temp / 'submission.lua'), '--author', author['login'],
                    '--owner', str(author['id']), '--review', str(review),
                    '--feedback', str(temp / 'feedback')], env=env, check=True)
    sha = command('git', 'rev-parse', 'HEAD').decode().strip()
    changed = set(command('git', 'diff', '--no-renames', '--name-only', before, sha).decode().splitlines())
    allowed = {'registry/owners.json', 'registry/index.json'}
    extra = changed - allowed
    require(allowed <= changed and len(extra) == 1, 'Unexpected output tree.')
    path = extra.pop()
    require(re.fullmatch(r'plugins/[A-Za-z][A-Za-z0-9_.-]{0,63}/[0-9.]+/main\.lua', path),
            'Unexpected output path.')
    require(command('git', 'show', sha + ':' + path) == (temp / 'submission.lua').read_bytes(), 'Unexpected source.')
    verify(sha, before, False)
    current()
    require(api('git/ref/heads/main')['object']['sha'] == before, 'Catalog changed, retry.')
    branch = f"yuri/review-{number}-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    command('gh', 'auth', 'setup-git', '--hostname', 'github.com')
    command('git', 'push', 'origin', f'{sha}:refs/heads/{branch}')
    pr = api('pulls', verb='POST', base='main', head=branch, title=f'Workshop submission #{number}',
             body=f'Checked source for #{number}. [Review]({run_url})')
    require(pr['head']['sha'] == sha and pr['base']['sha'] == before, 'PR state changed.')
    checks(sha)
    for _ in range(15):
        time.sleep(2)
        latest = api(f"pulls/{pr['number']}")
        require(latest['state'] == 'open' and latest['head']['sha'] == sha
                and latest['base']['sha'] == before, 'Proposal changed.')
        if latest['mergeable_state'] == 'clean':
            break
    else:
        raise SystemExit('Required checks pending. No automatic merge.')
    current()
    merged = api(f"pulls/{pr['number']}/merge", verb='PUT', sha=sha, merge_method='merge')
    require(merged.get('merged') is True, 'Not merged.')
    output('merged', pr['number'])


def reply():
    kind = os.environ.get('OUTCOME', '')
    text = {'published': '已通过校验及 AI 审核，插件已收录。',
            'pending': '待审。AI 审核暂不可用，投稿已保留，不会自动放行。',
            'invalid': '未通过投稿检查。请检查单文件格式、声明、作者及版本号，再编辑此投稿。',
            'error': '投稿尚未完成，保留待处理。'}.get(kind, '投稿尚未完成。')
    if kind in ('pending', 'invalid'):
        note = base64.b64decode(os.environ.get('NOTE', ''), validate=True).decode().strip()
        if note and len(note) <= 500 and not re.search(r'[@<>\[\]`\r\n]', note):
            text = note
    current()
    api(f'issues/{number}/comments', verb='POST', body=text + f'\n\n[工作流记录]({run_url})')
    if kind == 'published':
        api(f'issues/{number}', verb='PATCH', state='closed')


if __name__ == '__main__':
    repo = os.environ['GITHUB_REPOSITORY']
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
    is_pr = 'pull_request' in event
    row = event.get('pull_request') or event['issue']
    author = row['user']
    number = int(row['number'])
    temp = Path(os.environ['RUNNER_TEMP'])
    base = event['pull_request']['base']['sha'] if is_pr else os.environ['GITHUB_SHA']
    run_url = f"https://github.com/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    {'review': review, 'intake': intake, 'publish': publish, 'reply': reply, 'maintenance': maintenance}[sys.argv[1]]()
