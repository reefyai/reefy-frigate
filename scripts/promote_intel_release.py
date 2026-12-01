"""Promote one qualified Intel package without publishing NVIDIA."""
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request

from registry import Registry, verify_labels


def promote(source, root, github, registry):
    if not re.fullmatch('[a-f0-9]{40}', source):
        raise ValueError('An exact qualified source is required')
    runs = github('actions/workflows/release-check.yml/runs?head_sha=' + source + '&status=success&per_page=50')['workflow_runs']
    qualified = False
    for run in runs:
        if run['head_sha'] != source or run['conclusion'] != 'success' or run['status'] != 'completed':
            continue
        jobs = github('actions/runs/' + str(run['id']) + '/jobs?per_page=100')['jobs']
        required = {'manifests', 'regression (intel)', 'regression (nvidia)'}
        if {j['name'] for j in jobs} == required and all(j['status'] == 'completed' and j['conclusion'] == 'success' for j in jobs):
            qualified = True
            break
    if not qualified:
        raise ValueError('Exact source lacks a complete successful release gate')
    manifest = json.loads((root / 'intel/app.json').read_text())
    base = json.loads((root / 'upstream-lock.json').read_text())['intel']
    if (not re.fullmatch(r'\d+\.\d+\.\d+-reefy\.\d{4}-\d{2}-\d{2}-\d{2}', manifest['version'])
            or manifest['slug'] != 'frigate-intel'
            or manifest['image'] != 'ghcr.io/reefyai/reefy-frigate:' + manifest['version']
            or manifest['upstream_image'] != base['image'] or '-tensorrt' in base['image']):
        raise ValueError('Only Intel may be promoted')
    candidate = registry.manifest('sha-' + source + '-intel')
    if not candidate:
        raise ValueError('Qualified Intel candidate missing')
    raw, media, digest = candidate
    verify_labels(registry.labels(raw), source, manifest, base)
    existing = registry.manifest(manifest['version'])
    if existing and existing[2] != digest:
        raise ValueError('Refusing to overwrite immutable Intel image')
    try:
        tag = github('git/ref/tags/' + manifest['version'])
        if tag['object']['sha'] != source:
            raise ValueError('Intel source tag points elsewhere')
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        tag = None
    # Reads only: the held NVIDIA package must not change during promotion.
    held_version = json.loads((root / 'nvidia/app.json').read_text())['version']
    held = registry.manifest(held_version)
    held_digest = held[2] if held else None
    if not existing:
        with registry.request('manifests/' + manifest['version'], method='PUT', data=raw, media=media) as response:
            if response.headers['Docker-Content-Digest'] != digest:
                raise ValueError('Promoted Intel digest differs')
    if not tag:
        github('git/refs', {'ref': 'refs/tags/' + manifest['version'], 'sha': source})
    after = registry.manifest(held_version)
    if (after[2] if after else None) != held_digest:
        raise ValueError('Held NVIDIA package changed externally')
    return {'variant': 'intel', 'source': source, 'version': manifest['version'], 'digest': digest,
            'reused_tested_digest': True, 'nvidia_registry_writes': 0, 'nvidia_source_tag_writes': 0}


def main():
    repository = os.environ['GITHUB_REPOSITORY']
    def github(path, data=None):
        request = urllib.request.Request('https://api.github.com/repos/' + repository + '/' + path,
            data=json.dumps(data).encode() if data is not None else None,
            headers={'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'],
                     'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28'})
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    print(json.dumps(promote(os.environ['RELEASE_SOURCE'], Path(os.environ['RELEASE_PROJECT_ROOT']), github, Registry(write=True))))


if __name__ == '__main__':
    main()
