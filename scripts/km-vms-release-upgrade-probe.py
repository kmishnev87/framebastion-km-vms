"""Exercise the normal schema-update pipeline on synthetic release fixtures only."""
from __future__ import annotations

import json
import os
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path

from sqlalchemy import select, text

from app.core.version import APP_VERSION
from app.db.session import SessionLocal, engine
from app.models import Camera, User
from app.models.recording import ArchiveExportJob, RecordingSegment
from app.services import bootstrap, schema_update_control as control
from app.services import schema_update_pipeline as pipeline
from app.services.schema_versioning import CURRENT_SCHEMA_VERSION, schema_version_status

ROOT = Path('/upgrade-fixture')
OWNER = 'release-smoke-owner'
CLIP = '1c6df60d-105c-41d8-83da-518ba7968d0d'
PACKAGE = '806152a4-4318-4bfc-8833-5b530f34c96e'
TIME = datetime(2026, 1, 1)


def write(path: Path, payload: dict) -> None:
    assert path.is_relative_to(ROOT)
    path.parent.mkdir(parents=True, exist_ok=True)
    control.atomic_write(path, payload)


def assert_fixture() -> None:
    url = engine.url
    assert os.environ.get('KMVMS_SCHEMA_SMOKE') == '1'
    assert url.host == '127.0.0.1' and url.username == 'upgradecheck' and re.fullmatch(r'upgradecheck_[a-z0-9_]+', url.database or '')
    assert control.CONTROL_ROOT == ROOT / 'control' and control.RELEASE_PATH == ROOT / '.km-vms-release.json'
    assert os.environ.get('KMVMS_DB_BACKUP_ROOT') == str(ROOT / 'backups')


def seed(variant: str) -> None:
    bootstrap.init_db()
    with SessionLocal() as db:
        if variant == 'retired':
            db.execute(text('ALTER TABLE system_settings ADD COLUMN IF NOT EXISTS system_name VARCHAR(100) NULL'))
        owner = User(username=OWNER, password_hash='fixture-not-a-login', role='owner', is_active=True)
        camera = Camera(name='Release test', storage_folder_name='release-test', host='192.0.2.1', port=554, protocol='rtsp', enabled=False)
        db.add_all((owner, camera))
        db.flush()
        db.add(RecordingSegment(camera_id=camera.id, file_path='fixture-recording.mkv', relative_path='fixture-recording.mkv',
                                started_at=TIME, status='finalized', container_format='mkv'))
        db.add(ArchiveExportJob(id=CLIP, actor_user_id=owner.id, camera_id=camera.id,
                               camera_label_snapshot=camera.name, status='done', start_ts=TIME, end_ts=TIME, expires_at=TIME))
        if CURRENT_SCHEMA_VERSION == 19:
            db.add(ArchiveExportJob(id=PACKAGE, actor_user_id=owner.id, camera_label_snapshot='package',
                                   package_items=[{'camera_id': camera.id}], status='done', start_ts=TIME, end_ts=TIME, expires_at=TIME))
        db.commit()
        print(f'seed_{APP_VERSION}=' + control.database_shape_fingerprint(db), flush=True)


def assert_preserved(db, *, legacy_package: bool) -> None:
    owner = db.scalar(select(User).where(User.username == OWNER))
    # Read only columns common to both runtimes before applying migrations.
    clip = db.execute(select(ArchiveExportJob.actor_user_id, ArchiveExportJob.camera_id, ArchiveExportJob.status)
                      .where(ArchiveExportJob.id == CLIP)).one()
    camera = db.get(Camera, clip.camera_id)
    assert owner.is_active and owner.role == 'owner' and clip.actor_user_id == owner.id and clip.status == 'done'
    assert camera.name == 'Release test' and db.scalar(select(RecordingSegment.file_path)) == 'fixture-recording.mkv'
    assert (db.scalar(select(ArchiveExportJob.id).where(ArchiveExportJob.id == PACKAGE)) is not None) == legacy_package


def stage_request(source, source_commit, target_commit, *, profile):
    assert re.fullmatch(r'\d+\.\d+\.\d+', source)
    assert all(re.fullmatch(r'[0-9a-f]{40}', value) for value in (source_commit, target_commit))
    now = control.utc_now()
    request_id = 'update-' + uuid.uuid4().hex
    target_source = {'kind': 'trusted_manifest', 'channel': 'public-github', 'version': APP_VERSION,
                     'commit': target_commit, 'apply_ref': target_commit, 'ref': 'v' + APP_VERSION,
                     'repo': 'kmishnev87/framebastion-km-vms', 'source_type': 'github_tarball'}
    actor = {'user_id': 1, 'role': 'owner'}
    request = {'schema_version': 1, 'request_id': request_id, 'requested_at': now,
               'confirmed': True, 'intent': 'apply_update', 'preflight_required': True,
               'requested_by': actor, 'source': target_source, 'status_path': 'data/update-control/update-status.json'}
    if profile == 'current':
        actor.update(username=OWNER, ip_address=None, user_agent=None)
        request.update(schema_version=2, submission_id=str(uuid.uuid4()), apply_candidate={'source': 'live_check',
            'snapshot': {'available': False, 'fresh': False, 'age_seconds': None, 'fresh_for_seconds': 0}})
    else:
        assert profile == 'terminal'
        target_source['channel'] = 'host-terminal'
    write(control.REQUEST_PATH, request)
    write(control.PRE_OVERLAY_IDENTITY_PATH, {'schema_version': 1, 'request_id': request_id,
          'installed_version': source, 'installed_commit': source_commit, 'identity_mode': 'trusted_release',
          'slot_id': None, 'inventory_sha256': None, 'recorded_at': now})
    write(control.RELEASE_PATH, {'schema_version': 1, 'product': 'KM VMS', 'version': APP_VERSION,
          'release_channel': 'public-github', 'source_kind': 'github-release', 'source_repo': target_source['repo'],
          'source_ref': 'v' + APP_VERSION, 'commit_sha': target_commit, 'installed_at': now,
          'installed_by': 'slot_engine', 'metadata_source': 'trusted_release_slot', 'metadata_status': 'complete'})
    write(control.UPDATE_STATUS_PATH, {'schema_version': 1, 'request_id': request_id, 'status': 'preparing',
          'target_version': APP_VERSION, 'expected_commit': target_commit, 'source': target_source})


def migrate(source: str, source_commit: str, target_commit: str, profile: str) -> None:
    stage_request(source, source_commit, target_commit, profile=profile)
    legacy_version = control.SOURCE_SCHEMA_VERSIONS[source]
    with SessionLocal() as db:
        context, before = pipeline.read_only_update_preflight(db)
        assert context.installed_version == source and context.installed_commit == source_commit
        assert before['previous_runtime_compatibility']['status'] == 'compatible', before
        assert before['migration_required'] == (legacy_version < CURRENT_SCHEMA_VERSION)
        assert_preserved(db, legacy_package=legacy_version == 19)
    pipeline.run_update_migration()
    with SessionLocal() as db:
        assert control.target_shape_is_exact(db)[0]
        assert_preserved(db, legacy_package=legacy_version == 19)
        if before['migration_required']:
            from app.models.schema_version import SchemaVersionState
            from app.services.schema_runtime_compatibility import validate_runtime_compatibility
            validate_runtime_compatibility(db, db.get(SchemaVersionState, 'current'), legacy_version)
            assert list((ROOT / 'backups').rglob('*.dump')), 'No automatic PostgreSQL backup'
    bootstrap.init_db()
    stage_request(source, source_commit, target_commit, profile=profile)
    with SessionLocal() as db:
        _context, retry = pipeline.read_only_update_preflight(db)
        assert not retry['migration_required'], 'Retry after application rollback must not repeat DDL'
    print(f'upgrade_{source}_to_{APP_VERSION}=PASS', flush=True)


def previous() -> None:
    bootstrap.init_db()
    with SessionLocal() as db:
        assert schema_version_status(db)['status'] == 'current'
        assert_preserved(db, legacy_package=CURRENT_SCHEMA_VERSION == 19)
        media_id = ROOT / 'ready-export-id.txt'
        if media_id.exists():
            built_package = db.get(ArchiveExportJob, media_id.read_text(encoding='utf-8'))
            if CURRENT_SCHEMA_VERSION < 19:
                assert built_package is None
            elif CURRENT_SCHEMA_VERSION == 19:
                assert built_package is not None and built_package.status == 'done' and built_package.package_items
        db.get(ArchiveExportJob, CLIP).title = 'written-by-previous-release'
        db.commit()
        assert db.get(ArchiveExportJob, CLIP).title == 'written-by-previous-release'
    print(f'rollback_runtime_{APP_VERSION}=PASS', flush=True)


def fresh() -> None:
    pipeline.run_default_pipeline()
    bootstrap.init_db()
    with SessionLocal() as db:
        assert schema_version_status(db)['status'] == 'current' and control.target_shape_is_exact(db)[0]
    print(f'fresh_{APP_VERSION}=PASS', flush=True)


if __name__ == '__main__':
    assert_fixture()
    globals()[{'seed': 'seed', 'upgrade': 'migrate', 'previous': 'previous', 'fresh': 'fresh'}[sys.argv[1]]](*sys.argv[2:])
