import json, os, subprocess, sys
import hashlib
from jsonschema import Draft7Validator

# The CLI may inspect a proposed tree, but never imports or executes its contents.
TREE = sys.argv[1] if len(sys.argv) > 1 else 'HEAD'
BASE = os.getenv('PREVIOUS')
MAINTENANCE = os.getenv('MAINTENANCE') == 'true'

def require(condition, reason):
    if not condition:
        raise SystemExit(reason)

def git(*args):
    return subprocess.check_output(['git', *args])

def read(path):
    require(git('ls-tree', TREE, '--', path).startswith(b'100644 blob '), 'Expected a regular file')
    require(int(git('cat-file', '-s', TREE + ':' + path)) <= 1048576, 'Catalog exceeds 1 MiB')
    data = git('show', TREE + ':' + path)
    require(len(data) <= 1048576, 'Catalog exceeds 1 MiB')
    return json.loads(data.decode('utf-8'))

schema = json.loads(git('show', (BASE if MAINTENANCE else TREE) + ':schemas/index.schema.json'))
Draft7Validator.check_schema(schema)
index = read('registry/index.json')
Draft7Validator(schema).validate(index)
for section in ('categories', 'featured'):
    require(index[section] == read('registry/' + section + '.json'), 'Stale index: ' + section)

def keyed(rows):
    result = {row['id']: row for row in rows}
    require(len({name.lower() for name in result}) == len(rows), 'Duplicate id')
    return result

categories = keyed(index['categories'])
plugins = keyed(index['plugins'])
require(set(index['featured']) <= plugins.keys(), 'Unknown featured plugin')
owners = read('registry/owners.json')
require(isinstance(owners, dict), 'Missing owner records')
for key, owner in owners.items():
    require(owner['id'].lower() == key and owner['owner'].isascii() and owner['owner'].isdigit(), 'Invalid owner record')
for key, plugin in plugins.items():
    owner = owners[key.lower()]
    require(owner['id'] == key and owner['version'] == plugin['version'], 'Stale owner record')
previous = BASE
if previous and previous.strip('0'):
    old_bytes = git('show', previous + ':registry/index.json')
    old = json.loads(old_bytes)
    require(old_bytes == git('show', TREE + ':registry/index.json') or index['revision'] > old['revision'], 'Increase the registry revision')
    if git('ls-tree', BASE, '--', 'registry/owners.json'):
        old_owners = json.loads(git('show', BASE + ':registry/owners.json'))
        for key, owner in old_owners.items():
            require(owner['id'] == owners[key]['id'] and owner['owner'] == owners[key]['owner'], 'Owner record changed')
    if MAINTENANCE:
        require(git('merge-base', BASE, TREE).strip().decode() == BASE, 'Update branch with the latest main first')
        changed = git('diff', '--no-renames', '--name-only', '-z', BASE, TREE).split(b'\0')
        require(not any(path.startswith((b'plugins/', b'submissions/')) or path == b'registry/owners.json' for path in changed), 'Use single-file submission')
        old_plugins = keyed(old['plugins'])
        require(all(old_plugins.get(k) == v for k,v in plugins.items()), 'Plugin changes require an approved submission')
    require(set(old['revoked']) <= set(index['revoked']), 'Revocation list must be append-only')
    for entry in old['plugins']:
        new = plugins.get(entry['id'])
        if new is None:
            require(entry['sha256'] in index['revoked'], 'Revoke removed versions')
        elif entry['version'] == new['version']:
            for key in ('commit', 'path', 'sha256', 'permissions', 'minSdk', 'platforms'):
                require(entry[key] == new[key], 'New code or permissions require a version bump')
        else:
            require(tuple(map(int, new['version'].split('.'))) > tuple(map(int, entry['version'].split('.'))), 'Downgrade rejected')

for identifier, entry in plugins.items():
    require(entry['category'] in categories, 'Unknown category')
    require(entry['sha256'] not in index['revoked'], 'Revoked source')
    path = 'plugins/' + identifier + '/' + entry['version'] + '/main.lua'
    require(path == entry['path'], 'Noncanonical source path')
    commit = entry['commit']
    git('merge-base', '--is-ancestor', commit, TREE)
    require(git('ls-tree', commit, '--', path).startswith(b'100644 blob '), 'Expected reviewed regular file')
    ref = commit + ':' + path
    require(0 < int(git('cat-file', '-s', ref)) <= 65536, 'Source size outside limits')
    source = git('cat-file', 'blob', ref)
    source.decode('utf-8')
    require(hashlib.sha256(source).hexdigest() == entry['sha256'], 'Source digest mismatch')
    require(git('show', TREE + ':' + path) == source, 'Pinned source modified')
print('Validated', len(plugins), 'plugin(s), revision', index['revision'])
