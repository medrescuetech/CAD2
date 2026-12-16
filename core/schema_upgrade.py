"""Upgrade deployments whose incidents table predates the shared core."""
import uuid

from sqlalchemy import inspect, text


_INCIDENT_COLUMNS = {
    'incident_uuid': 'VARCHAR(36)',
    'owning_application': 'VARCHAR(16)',
    'event_workspace_id': 'INTEGER REFERENCES event_workspace (id)',
    'event_location_id': 'INTEGER REFERENCES event_location (id)',
    'lifecycle_status': 'VARCHAR(24)',
    'escalation_mode': 'VARCHAR(32)',
    'escalated_at': 'TIMESTAMP',
    'responsible_user_id': 'INTEGER REFERENCES users (id)',
    'row_version': 'INTEGER NOT NULL DEFAULT 1',
    'closed_at': 'TIMESTAMP',
    'closed_by_id': 'INTEGER REFERENCES users (id)',
    'closure_outcome': 'VARCHAR(64)',
    'urgent_update': 'BOOLEAN DEFAULT FALSE',
    'coordinate_source': 'VARCHAR(32)',
    'coordinate_accuracy_m': 'FLOAT',
}


def _upgrade_intake_table(engine):
    inspector = inspect(engine)
    if 'intake' not in inspector.get_table_names():
        return
    present = {column['name'] for column in inspector.get_columns('intake')}
    if 'ampds_code' in present:
        return
    with engine.begin() as conn:
        present = {column['name'] for column in inspect(conn).get_columns('intake')}
        if 'ampds_code' not in present:
            conn.exec_driver_sql('ALTER TABLE intake ADD COLUMN ampds_code VARCHAR(20)')


def upgrade_schema(engine, metadata):
    _upgrade_intake_table(engine)
    present = {column['name'] for column in inspect(engine).get_columns('incidents')}
    if _INCIDENT_COLUMNS.keys() <= present:
        return

    with engine.begin() as conn:
        if engine.dialect.name == 'sqlite':
            conn.exec_driver_sql('BEGIN IMMEDIATE')
        elif engine.dialect.name == 'postgresql':
            conn.exec_driver_sql('LOCK TABLE incidents IN ACCESS EXCLUSIVE MODE')

        present = {column['name'] for column in inspect(conn).get_columns('incidents')}
        if _INCIDENT_COLUMNS.keys() <= present:
            return
        for name, ddl in _INCIDENT_COLUMNS.items():
            if name not in present:
                conn.exec_driver_sql(f'ALTER TABLE incidents ADD COLUMN {name} {ddl}')

        conn.execute(text("""
            UPDATE incidents
            SET lifecycle_status = CASE lower(status)
                WHEN 'closed' THEN 'CLOSED'
                WHEN 'pending' THEN 'PENDING'
                ELSE 'NEW'
            END
            WHERE lifecycle_status IS NULL
        """))
        conn.execute(text(
            "UPDATE incidents SET owning_application = 'MAIN' WHERE owning_application IS NULL"
        ))
        conn.execute(text("UPDATE incidents SET row_version = 1 WHERE row_version IS NULL"))
        conn.execute(text("UPDATE incidents SET urgent_update = FALSE WHERE urgent_update IS NULL"))
        conn.execute(text("""
            UPDATE incidents SET closed_at = updated_at
            WHERE lifecycle_status = 'CLOSED' AND closed_at IS NULL
        """))
        incident_ids = conn.execute(text(
            'SELECT id FROM incidents WHERE incident_uuid IS NULL'
        )).scalars().all()
        if incident_ids:
            conn.execute(text('UPDATE incidents SET incident_uuid = :uuid WHERE id = :id'), [
                {'id': incident_id, 'uuid': str(uuid.uuid4())}
                for incident_id in incident_ids
            ])

        for index in metadata.tables['incidents'].indexes:
            if any(column.name in _INCIDENT_COLUMNS for column in index.columns):
                index.create(conn, checkfirst=True)
