#!/usr/bin/env python3
"""Fail the ready-image release if the real database update/rollback path fails."""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import tarfile
import tempfile
import time
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / 'scripts/km-vms-release-upgrade-probe.py'


def git(*args: str) -> str:
    return subprocess.check_output(['git', *args], cwd=ROOT, encoding='utf-8', timeout=30).strip()


def docker(*args: str, **options):
    return subprocess.run(['docker', *args], timeout=options.pop('timeout', 120), check=options.pop('check', True), **options)


def previous_releases(commit):
    lineage = json.loads(git('show', f'{commit}:release/km-vms-update-lineage.json'))
    release = json.loads(git('show', f'{commit}:release/km-vms-release.json'))
    contracts = {
        'apps/api/app/services/schema_versioning.py': 'CURRENT_SCHEMA_VERSION',
        'apps/api/app/services/schema_update_control.py': 'TARGET_SCHEMA_VERSION',
        'scripts/km-vms-update-helper.py': 'CURRENT_PRODUCT_DB_SCHEMA_VERSION',
        'scripts/km_vms_bridge/contracts.py': 'CURRENT_PRODUCT_DB_SCHEMA_VERSION',
    }
    revisions = set()
    for path, name in contracts.items():
        nodes = ast.parse(git('show', f'{commit}:{path}')).body
        values = [ast.literal_eval(node.value) for node in nodes if isinstance(node, ast.Assign)
                  and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)]
        if len(values) != 1 or type(values[0]) is not int:
            raise ValueError(f'Missing exact revision in {path}')
        revisions.add(values[0])
    if len(revisions) != 1:
        raise ValueError('API, update helper and rollback bridge schema revisions disagree')
    versions = list(lineage['tag_commits'])
    if len(versions) < 2 or not all(re.fullmatch(r'\d+\.\d+\.\d+', version) for version in versions):
        raise ValueError('Two previous release lineages are required')
    major, minor, patch = (int(value) for value in release['version'].split('.'))
    previous = f'{major}.{minor}.{patch - 1}' if patch else f'{major}.{minor - 1}.29'
    if versions[-1] != previous:
        raise ValueError('Immediate predecessor is missing from the release lineage')
    # Test the immediate predecessor, plus the nearest previous schema family
    # on this release channel, even if several versions used the same schema.
    schema = lineage['schema_versions'][previous]
    current = revisions.pop()
    if current < schema or (current != schema or 'schema_update' in release) and release.get('schema_update') != {
            'mode': 'managed', 'target_version': current}:
        raise ValueError('The release descriptor should name the exact managed schema revision')
    if any(release.get(flag) is not False for flag in ('requires_backup', 'requires_manual_action', 'requires_migration')):
        raise ValueError('This release would disable the built-in update button')
    distinct = next((v for v in reversed(versions[:-1]) if lineage['schema_versions'][v] != schema), None)
    result = []
    for version in (previous, distinct or versions[-2]):
        tag = f'refs/tags/v{version}'
        sha = git('rev-parse', '--verify', f'{tag}^{{commit}}')
        if sha != lineage['tag_commits'][version]:
            raise ValueError(f'Published update lineage and {tag} disagree')
        result.append((version, sha))
    return result


def run_checks(commit, image):
    if git('rev-parse', 'HEAD') != commit:
        raise ValueError('Run the upgrade gate on the exact candidate checkout')
    if git('diff', '--name-only', 'HEAD', '--', 'scripts/km-vms-release-upgrade-probe.py'):
        raise ValueError('The upgrade probe differs from the accepted commit')
    matrix = previous_releases(commit)
    compose = git('show', f'{commit}:docker-compose.yml')
    postgres = re.search(r'^\s+image: (postgres:[\w.-]+@sha256:[0-9a-f]{64})\s*$', compose, re.M)
    if postgres is None:
        raise ValueError('Cannot find the pinned PostgreSQL image')
    postgres = postgres.group(1)
    if docker('image', 'inspect', postgres, check=False, capture_output=True).returncode:
        docker('pull', postgres, timeout=300)
    db_name = f'km-vms-upgrade-ci-{uuid.uuid4().hex}'
    secret = uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix='km-vms-upgrade-ci-') as tmp:
        stage = Path(tmp)
        assets = stage / 'release'
        assets.mkdir()
        for version, sha in [*matrix, ('candidate', commit)]:
            path = assets / version
            path.mkdir()
            archive = stage / f'{version}.tar'
            paths = ['release'] if version == 'candidate' else ['release', 'apps/api/app']
            subprocess.run(['git', 'archive', '--output', str(archive), sha, '--', *paths],
                           cwd=ROOT, check=True, timeout=30)
            with tarfile.open(archive) as source:
                source.extractall(path, filter='data')

        docker('run', '-d', '--rm', '--name', db_name, '--network', 'none',
               '--tmpfs', '/var/lib/postgresql/data:rw,size=512m', '-e', 'POSTGRES_USER=upgradecheck',
               '-e', f'POSTGRES_PASSWORD={secret}', postgres, stdout=subprocess.DEVNULL)
        fixtures = {}
        try:
            for _ in range(30):
                if docker('exec', db_name, 'pg_isready', '-h', '127.0.0.1', '-U', 'upgradecheck',
                          check=False, capture_output=True).returncode == 0:
                    break
                time.sleep(1)
            else:
                raise RuntimeError('Isolated PostgreSQL did not come up')

            def fixture(db):
                docker('exec', db_name, 'createdb', '-U', 'upgradecheck', db)
                # The product deliberately writes mode-0700 backup/control
                # directories. Let Docker own this temporary filesystem rather
                # than leaving root-owned files in the release runner's tree.
                volume = f'{db_name}-{db}'
                docker('volume', 'create', '--label', 'org.km-vms.purpose=release-upgrade-check', volume,
                       stdout=subprocess.DEVNULL)
                fixtures[db] = volume

            def probe(db, source, phase, *args):
                directory = assets / source
                env = {'APP_ENV': 'production', 'PYTHONPATH': '/app', 'KMVMS_SCHEMA_SMOKE': '1',
                       'DATABASE_URL': f'postgresql+psycopg://upgradecheck:{secret}@127.0.0.1:5432/{db}',
                       'JWT_SECRET': secret, 'ENCRYPTION_KEY': secret,
                       'UPDATE_CONTROL_ROOT': '/upgrade-fixture/control',
                       'KMVMS_RELEASE_IDENTITY_FILE': '/upgrade-fixture/.km-vms-release.json',
                       'KMVMS_DB_BACKUP_ROOT': '/upgrade-fixture/backups',
                       'KMVMS_UPDATE_LINEAGE_FILE': '/app/release/km-vms-update-lineage.json',
                       'STORAGE_ROOT': '/upgrade-fixture/archive', 'STORAGE_PREVIEWS': '/upgrade-fixture/previews',
                       'STORAGE_EXPORTS': '/upgrade-fixture/exports'}
                if source != 'candidate':
                    old_code = ['--mount', f'type=bind,source={directory}/apps/api/app,target=/app/app,readonly']
                else:
                    old_code = []
                options = [part for key, value in env.items() for part in ('-e', f'{key}={value}')]
                result = docker('run', '--rm', '--network', f'container:{db_name}', *options, *old_code,
                    '--mount', f'type=bind,source={directory}/release,target=/app/release,readonly',
                    '--mount', f'type=volume,source={fixtures[db]},target=/upgrade-fixture',
                    '--mount', f'type=bind,source={PROBE},target=/upgrade-check.py,readonly',
                    image, 'python', '/upgrade-check.py', phase, *args, check=False, timeout=180)
                if result.returncode:
                    raise RuntimeError(f'Upgrade gate failed for {source}: {phase}')

            for version, sha in matrix:
                for variant, profile in [('standard', 'current'), ('retired', 'terminal')]:
                    db = f'upgradecheck_{version.replace(".", "_")}_{variant}'
                    fixture(db)
                    probe(db, version, 'seed', variant)
                    probe(db, 'candidate', 'upgrade', version, sha, commit, profile)
                    probe(db, version, 'previous')
            fixture('upgradecheck_fresh')
            probe('upgradecheck_fresh', 'candidate', 'fresh')
        finally:
            docker('stop', '--time', '5', db_name, check=False, stdout=subprocess.DEVNULL)
            for volume in fixtures.values():
                docker('volume', 'rm', volume, stdout=subprocess.DEVNULL)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--image', required=True)
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9a-f]{40}', args.commit) or not re.fullmatch(r'sha256:[0-9a-f]{64}', args.image):
        parser.error('Expected an exact commit and a local API image digest')
    try:
        run_checks(args.commit, args.image)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f'Release upgrade gate failed: {error}\n')
