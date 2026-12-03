"""One logical export queue; package rows invisible to a single-clip runtime."""
from __future__ import annotations

from sqlalchemy import MetaData, inspect, literal, select, text, union_all
from sqlalchemy.orm.exc import NoResultFound

from app.models.recording import ArchiveExportJob, ArchiveExportPackageJob, LEGACY_EXPORT_SINGLE_CHECK


_MODELS = (ArchiveExportJob, ArchiveExportPackageJob)
PACKAGE_SCHEMA = "kmvms_exports"
PACKAGE_TABLE = ArchiveExportPackageJob.__tablename__


def create_package_store(bind) -> None:
    logical = ArchiveExportPackageJob.__table__
    if bind.dialect.name != "postgresql":
        logical.create(bind, checkfirst=True)
        return

    # Older immutable runtimes insist on the exact set of public *tables*.
    # Keep the new heap out of that set. A simple, automatically updatable
    # public view is the new ORM's entry point; no custom DML triggers.
    metadata = MetaData()
    for parent in ("users", "cameras"):
        logical.metadata.tables[parent].to_metadata(metadata, schema="public")
    table = logical.to_metadata(metadata, schema=PACKAGE_SCHEMA,
                                referred_schema_fn=lambda *_args: "public")
    bind.execute(text(f"CREATE SCHEMA IF NOT EXISTS {PACKAGE_SCHEMA}"))
    table.create(bind, checkfirst=True)
    if PACKAGE_TABLE not in inspect(bind).get_view_names(schema="public"):
        columns = ", ".join(table.columns.keys())
        bind.execute(text(f"CREATE VIEW public.{PACKAGE_TABLE} AS SELECT {columns} FROM {PACKAGE_SCHEMA}.{PACKAGE_TABLE}"))


def verify_package_store(db) -> None:
    connection = db.connection()
    inspector = inspect(connection)
    pg = connection.dialect.name == "postgresql"
    schema = PACKAGE_SCHEMA if pg else None
    table = ArchiveExportPackageJob.__table__
    if not inspector.has_table(table.name, schema=schema):
        raise RuntimeError("isolated_export_store_missing")
    actual = {column["name"]: column for column in inspector.get_columns(table.name, schema=schema)}
    if (set(actual) != set(table.columns.keys())
            or any(actual[column.name]["type"].compile(dialect=connection.dialect).upper() != column.type.compile(dialect=connection.dialect).upper()
                   or bool(actual[column.name]["nullable"]) != column.nullable or actual[column.name].get("default") is not None
                   for column in table.columns)
            or inspector.get_pk_constraint(table.name, schema=schema)["constrained_columns"] != ["id"]):
        raise RuntimeError("isolated_export_store_shape_invalid")
    if not pg:
        return

    expected_foreign = {(('actor_user_id',), 'public', 'users', ('id',), 'SET NULL'),
                        (('camera_id',), 'public', 'cameras', ('id',), 'SET NULL')}
    # The reflected SQL may omit the schema of a visible referenced table.
    # Bind the actual target namespace via its OID, not textual search_path.
    namespaces = dict(db.execute(text("""
        SELECT c.conname, ns.nspname
        FROM pg_constraint c JOIN pg_class parent ON parent.oid = c.confrelid
        JOIN pg_namespace ns ON ns.oid = parent.relnamespace
        WHERE c.conrelid = to_regclass(:name) AND c.contype = 'f'
    """), {"name": f"{schema}.{table.name}"}).tuples().all())
    foreign = {(tuple(f["constrained_columns"]), namespaces.get(f["name"]), f["referred_table"],
                tuple(f["referred_columns"]), f.get("options", {}).get("ondelete"))
               for f in inspector.get_foreign_keys(table.name, schema=schema)}
    indexes = {(i["name"], tuple(i["column_names"]), i["unique"]) for i in inspector.get_indexes(table.name, schema=schema)}
    expected_indexes = {(f"ix_{schema}_{table.name}_{column.name}", (column.name,), False)
                        for column in table.columns if column.index}
    view = inspector.get_view_definition(table.name, schema="public") or ""
    columns = ", ".join(table.columns.keys())
    expected_view = f"SELECT {columns} FROM {PACKAGE_SCHEMA}.{table.name};"
    checks = db.execute(text("""
        SELECT conname, convalidated, pg_get_constraintdef(oid)
        FROM pg_constraint WHERE conrelid = to_regclass(:name) AND contype = 'c'
    """), {"name": f"{schema}.{table.name}"}).all()
    if (foreign != expected_foreign or indexes != expected_indexes or " ".join(view.split()) != expected_view
            or checks != [("ck_archive_export_package_jobs_is_package", True, "CHECK (((package_items IS NOT NULL) AND (camera_id IS NULL)))")]):
        raise RuntimeError("isolated_export_store_projection_invalid")


def export_job_index(*columns):
    """SQL-side filtering/ordering across both stores. Keep hot queue queries narrow."""
    fields = columns or tuple(ArchiveExportJob.__table__.columns.keys())
    return union_all(*(
        select(literal(i).label("store"), *(getattr(model, name) for name in fields))
        for i, model in enumerate(_MODELS)
    )).subquery().c


def export_job_model(store):
    return _MODELS[store]


def single_clip_store_has_guard(db) -> bool:
    if db.get_bind().dialect.name != "postgresql":
        return False
    result = db.execute(text("""
        SELECT convalidated AND pg_get_constraintdef(oid) = 'CHECK ((package_items IS NULL))'
        FROM pg_constraint WHERE conrelid = 'archive_export_jobs'::regclass AND conname = :name
    """), {"name": LEGACY_EXPORT_SINGLE_CHECK}).scalar_one_or_none()
    if result is False:
        raise RuntimeError("legacy_export_store_guard_invalid")
    return result is True


def package_write_model(db):
    # Keep an actual v19 installation's package IDs visible to the v19
    # rollback runtime. Older installations never enable the mixed queue.
    if db.get_bind().dialect.name == "postgresql" and not single_clip_store_has_guard(db):
        return ArchiveExportJob
    return ArchiveExportPackageJob


def get_export_job(db, job_id, *, actor_id=None, lock=False, required=False):
    index = export_job_index("id", "actor_user_id")
    query = db.query(index.store).filter(index.id == job_id)
    if actor_id is not None:
        query = query.filter(index.actor_user_id == actor_id)
    row = query.one_or_none()
    if row is not None:
        query = db.query(export_job_model(row.store)).filter_by(id=job_id)
        if actor_id is not None:
            query = query.filter_by(actor_user_id=actor_id)
        if lock:
            query = query.populate_existing().with_for_update()
        return query.one() if required else query.one_or_none()
    if required:
        raise NoResultFound("Export job no longer exists")
    return None


def lock_export_request_id(db, job_id: str) -> None:
    # The per-user quota lock is not enough to prevent different users
    # claiming the same request UUID in different physical tables.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(814219, hashtext(:job_id))"), {"job_id": job_id})
