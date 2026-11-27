"""Physical historical DDL for disposable PostgreSQL compatibility tests."""
from sqlalchemy import text

from app.services import schema_update_control as control


def remove_post_v14_columns(db):
    # Seed rows with current ORM models first, then strip later additive DDL.
    # Use exact published column names, not whatever a future registry lists.
    for statement in (
        "ALTER TABLE system_settings DROP COLUMN group_recording",
        "ALTER TABLE system_settings DROP COLUMN archive_failover_enabled",
        "ALTER TABLE cameras DROP COLUMN recording_storage_state",
        "ALTER TABLE cameras DROP COLUMN recording_archive_root_id",
        "ALTER TABLE archive_migration_plans DROP COLUMN selected_camera_id",
    ):
        db.execute(text(statement))


def released_shapes(release):
    return frozenset((control.SOURCE_SHAPE_FINGERPRINTS[release],
                      *control.SOURCE_SHAPE_FINGERPRINT_ALTERNATES.get(release, ())))


def publish_v14_runtime_proof(db, monkeypatch):
    from app.services import schema_migrations, schema_runtime_compatibility, schema_versioning

    with monkeypatch.context() as historical:
        historical.setattr(schema_versioning, "CURRENT_SCHEMA_VERSION", 14)
        historical.setattr(schema_migrations, "CURRENT_SCHEMA_VERSION", 14)
        historical.setattr(control, "TARGET_SCHEMA_VERSION", 14)
        historical.setattr(control, "TARGET_SHAPE_FINGERPRINTS", released_shapes("1.0.5"))
        proof = schema_runtime_compatibility.publish_runtime_compatibility(db)
        db.commit()
    return proof
