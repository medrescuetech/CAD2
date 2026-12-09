import csv
import io
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier, Event
from uuid import UUID
from unittest.mock import Mock

import pytest

from sqlalchemy import create_engine, inspect, text

from app import create_app
from core import chronology, pcr, service
from core.models import (ChronologyEntry, EventLocation, EventLocationPack, EventResponseRule,
                         EventWorkspace, IncidentLink, Intake, OutboxEvent, PcrJob, Response)
from extensions import db
from models import Incident, Permission, Role, Unit, User


@pytest.fixture(autouse=True)
def isolate_login_context(app):
    with app.app_context():
        yield


def sign_in(client, role_name, permissions=None):
    username = f'review-{role_name}'
    role = Role.query.filter_by(name=role_name).first()
    if not role:
        role = Role(name=role_name, permissions=permissions)
    user = User(username=username, email=f'{username}@example.com',
                role=role, password='test-password')
    db.session.add(user)
    db.session.commit()
    response = client.post('/auth/login', data={'username': username, 'password': 'test-password'})
    assert response.status_code == 302
    return user


def test_dispatcher_can_assign_flag_acknowledge_and_close(client):
    sign_in(client, 'dispatcher')
    unit = Unit(name='Review dispatcher unit', status='available', active=True)
    incident = Incident(location='Review dispatcher location')
    db.session.add_all([unit, incident])
    db.session.commit()
    assert client.get('/cad-main').status_code == 200
    assert client.get('/admin/api/units').status_code == 200
    root = f'/api/core/incidents/{incident.id}'
    response = client.post(root + '/responses', json={'unit_id': unit.id})
    assert response.status_code == 201, response.json
    response_id = response.json['response']['id']
    response = client.patch(f'/api/core/responses/{response_id}/status',
                            json={'status': 'CANCELLED', 'reason': 'Test complete'})
    assert response.status_code == 200, response.json

    response = client.post(root + '/urgent-messages', json={'message': 'Urgent test'})
    assert response.status_code == 201, response.json
    urgent_id = response.json['urgent_message']['id']
    assert client.post(root + '/close', json={'outcome': 'resolved_on_scene'}).status_code == 409
    response = client.post(f'/api/core/urgent-messages/{urgent_id}/acknowledge')
    assert response.status_code == 200, response.json
    assert client.post(root + '/close', json={'outcome': 'resolved_on_scene'}).status_code == 200


def test_read_only_cannot_read_intakes_or_mutate_incident_warnings(client):
    sign_in(client, 'readonly')
    assert client.get('/api/core/intakes').status_code == 403
    assert client.get('/api/core/intakes/1').status_code == 403
    assert client.get('/api/core/incidents/1/duplicates').status_code == 403
    assert client.get('/api/core/incidents/1/alerts').status_code == 403
    assert client.post('/api/core/incidents/1/urgent-messages', json={'message': 'Test'}).status_code == 403
    assert client.post('/api/core/urgent-messages/1/acknowledge').status_code == 403
    assert client.post('/api/core/alerts/1/acknowledge', json={'reason': 'Test'}).status_code == 403


def test_editor_without_close_permission_cannot_close_via_legacy_routes(client):
    sign_in(client, 'review-editor', Permission.VIEW_INCIDENTS | Permission.EDIT_INCIDENT)
    incident = Incident(location='Review legacy closure')
    db.session.add(incident)
    db.session.commit()
    incident_id = incident.id
    payload = {'status': 'closed', 'resolution': 'None'}
    root = f'/api/incidents/{incident_id}'
    assert client.put(root + '/status', json=payload).status_code == 403
    assert client.put(root, json=payload).status_code == 400
    assert client.post(f'/incident/{incident_id}/status', json=payload).status_code == 403
    assert client.post(f'/incident/{incident_id}/close', json=payload).status_code == 403
    db.session.refresh(incident)
    assert incident.lifecycle_status == 'NEW'


@pytest.mark.parametrize(('permissions', 'expected'), [
    (Permission.EDIT_INCIDENT, 403),
    (Permission.CLOSE_INCIDENT, 403),
    (Permission.EDIT_INCIDENT | Permission.CLOSE_INCIDENT, 200),
])
def test_duplicate_cancellation_requires_edit_and_close_permission(client, permissions, expected):
    sign_in(client, f'duplicate-operator-{permissions}', Permission.VIEW_INCIDENTS | permissions)
    duplicate = Incident(incident_number=f'REVIEW-DUPLICATE-{permissions}', location='Duplicate call')
    survivor = Incident(incident_number=f'REVIEW-ORIGINAL-{permissions}', location='Original call')
    db.session.add_all([duplicate, survivor])
    db.session.commit()
    result = client.post(f'/api/core/incidents/{duplicate.id}/cancel-duplicate',
                         json={'surviving_incident_id': survivor.id})
    assert result.status_code == expected
    assert duplicate.lifecycle_status == ('DUPLICATE_CANCELLED' if expected == 200 else 'NEW')
    assert IncidentLink.query.filter_by(incident_id=duplicate.id).count() == int(expected == 200)


def test_legacy_case_routes_unit_changes_and_import_require_permissions(client):
    sign_in(client, 'delegated-user-manager', Permission.MANAGE_USERS)
    incident = Incident(location='Restricted incident')
    unit = Unit(name='Restricted unit')
    db.session.add_all([incident, unit])
    db.session.commit()
    for path in ('', f'/{incident.id}', f'/{incident.id}/units', f'/{incident.id}/logs'):
        assert client.get('/api/incidents' + path).status_code == 403
    assert client.post('/api/units/status', json={
        'unit_id': unit.id, 'status': 'out_of_service',
    }).status_code == 403
    assert unit.status == 'available'
    assert client.post('/admin/api/admin/users/import').status_code == 403


@pytest.mark.parametrize('can_access_intake', [False, True])
def test_incident_bundle_respects_intake_permissions(client, can_access_intake):
    permissions = Permission.VIEW_INCIDENTS
    if can_access_intake:
        permissions |= Permission.CREATE_INCIDENT
    sign_in(client, f'case-export-{permissions}', permissions)
    incident = Incident(location='Case export')
    db.session.add(incident)
    db.session.flush()
    intake = Intake(incident_id=incident.id, narrative='Intake-only notes')
    db.session.add(intake)
    db.session.commit()
    response = client.get(f'/api/core/incidents/{incident.id}/export')
    assert response.status_code == 200, response.json
    intakes = response.json['bundle']['intakes']
    assert intakes == ([intake.to_dict()] if can_access_intake else [])


def test_duplicate_lookup_returns_only_operational_summary(client):
    sign_in(client, 'review-viewer', Permission.VIEW_INCIDENTS)
    a = Incident(location='Review match', callback_number='0123456789')
    db.session.add(a)
    db.session.flush()
    b = Incident(location='Review match', caller='Private', callback_number='0123456789')
    db.session.add(b)
    db.session.commit()
    response = client.get(f'/api/core/incidents/{a.id}/duplicates')
    assert response.status_code == 200
    match, = response.json['candidates']
    assert match['incident']['id'] == b.id
    assert set(match['incident']) == {
        'id', 'incident_number', 'location', 'priority', 'lifecycle_status',
    }


def test_intake_contacts_are_masked_in_current_and_historical_chronology():
    intake = service.create_intake({'caller_name': 'Before', 'callback_number': '123'},
                                   actor=None)
    db.session.flush()
    service.update_intake(intake.id, {'caller_name': 'After'}, actor=None)
    legacy_entry = chronology.record(
        chronology.ChronologyAction.FIELD_CHANGED, entity_type='intake',
        entity_id=intake.id, intake_id=intake.id,
        payload={'field': 'callback_number', 'before': '123', 'after': '456'},
    )
    db.session.flush()
    current = ChronologyEntry.query.filter_by(intake_id=intake.id).order_by(
        ChronologyEntry.id.desc()).offset(1).first()
    for entry, before, after in ((legacy_entry, '123', '456'),
                                 (current, 'Before', 'After')):
        safe = entry.to_dict()
        assert safe['payload']['before'] == safe['payload']['after'] == '***'
        assert 'sensitive_payload' not in safe
        assert entry.to_dict(include_sensitive=True)['sensitive_payload'] == {
            'before': before, 'after': after,
        }


def test_route_preserves_call_taker_priority_and_queue_order(client, monkeypatch):
    sign_in(client, 'review-intake', Permission.VIEW_INCIDENTS | Permission.CREATE_INCIDENT)
    monkeypatch.setenv('PCR_ENABLED', '1')
    ordered = []
    for code, rank, label in (
        ('P1', Incident.PRIORITY_CRITICAL, 'Priority 1'),
        ('P2', Incident.PRIORITY_HIGH, 'Priority 2'),
        ('P3', Incident.PRIORITY_MEDIUM, 'Priority 3'),
        ('NONURGENT', Incident.PRIORITY_LOW, 'Non-urgent'),
    ):
        intake = client.post('/api/core/intakes', json={
            'priority_code': code, 'problem_text': 'Priority review',
        }).json['intake']
        result = client.post(f"/api/core/intakes/{intake['id']}/route",
                             json={'target': 'MAIN'})
        assert result.status_code == 201, result.json
        incident = result.json['incident']
        assert incident['priority'] == rank
        ordered.append(incident['id'])
        job_update = OutboxEvent.query.filter_by(
            incident_id=incident['id'], event_type=pcr.EVT_JOB_UPDATE).one()
        assert job_update.payload()['priority'] == label
    response = client.get('/api/core/queue')
    assert response.status_code == 200
    assert [row['id'] for row in response.json['unassigned'] if row['id'] in ordered] == ordered


def test_only_active_pack_rules_are_used():
    workspace = EventWorkspace(code='PACK-REVIEW', name='Pack review')
    db.session.add(workspace)
    db.session.flush()
    packs = [
        EventLocationPack(event_workspace_id=workspace.id, version=version, status=status)
        for version, status in enumerate(['RETIRED', 'STAGED', 'ACTIVE'], 1)
    ]
    db.session.add_all(packs)
    db.session.flush()
    db.session.add(EventLocation(event_workspace_id=workspace.id, pack_id=packs[1].id,
                                 location_name='Ready for activation'))
    db.session.add_all([
        EventResponseRule(event_workspace_id=workspace.id, pack_id=pack.id,
                          response_area='A', primary_responder=str(pack.version))
        for pack in packs
    ] + [
        EventResponseRule(event_workspace_id=workspace.id, response_area='B',
                          primary_responder='Standalone')
    ])
    db.session.flush()
    assert service.resolve_event_response(workspace.id, response_area='A')['primary_responder'] == '3'
    assert service.resolve_event_response(workspace.id, response_area='B')['primary_responder'] == 'Standalone'
    service.activate_location_pack(packs[1].id, actor=None)
    assert service.resolve_event_response(workspace.id, response_area='A')['primary_responder'] == '2'


def test_inactive_locations_and_empty_packs_do_not_replace_live_configuration():
    workspace = EventWorkspace(code='ACTIVE-PACK', name='Active pack')
    db.session.add(workspace)
    db.session.flush()
    live, preview = service.stage_location_pack(
        workspace.id,
        'location_name,map_reference,response_area,primary_responder,active\n'
        'South gate,S1,South,South crew,true\n'
        'Staff only,N1,North,North crew,false\n')
    assert preview['active'] == 1
    service.activate_location_pack(live.id)
    assert EventResponseRule.query.filter_by(pack_id=live.id).count() == 1
    # Simulate a rule that was imported from a disabled row before the fix.
    db.session.add(EventResponseRule(
        event_workspace_id=workspace.id, pack_id=live.id,
        map_reference='N1', response_area='North', primary_responder='North crew'))
    assert service.resolve_event_response(workspace.id, map_reference='N1')['primary_responder'] is None
    assert service.resolve_event_response(workspace.id, map_reference='S1')['primary_responder'] == 'South crew'

    for csv_text in ('invalid_header\nSomewhere\n', 'location_name,active\nDisabled,false\n'):
        empty, preview = service.stage_location_pack(workspace.id, csv_text)
        assert preview['active'] == 0
        with pytest.raises(service.ConflictError):
            service.activate_location_pack(empty.id)
        assert empty.status == EventLocationPack.STATUS_STAGED
        assert live.status == EventLocationPack.STATUS_ACTIVE


def test_retry_blocks_newer_pcr_event_only_for_same_job(monkeypatch):
    monkeypatch.setenv('PCR_ENABLED', '1')
    events = [
        OutboxEvent(incident_id=incident_id, event_type=pcr.EVT_JOB_UPDATE)
        for incident_id in (-101, -101, -102)
    ]
    db.session.add_all(events)
    db.session.commit()
    first, second, unrelated = events
    earlier = OutboxEvent.query.filter(OutboxEvent.id < first.id,
        OutboxEvent.event_type.like('pcr.%')).all()
    for event in earlier:
        event.next_attempt_at = datetime.utcnow() + timedelta(hours=1)
    db.session.commit()

    def deliver(cfg, event):
        if event == first:
            event.next_attempt_at = datetime.utcnow() + timedelta(seconds=60)
            return 'retry'
        return 'ok'

    mocked = Mock(side_effect=deliver)
    monkeypatch.setattr(pcr, '_deliver_one', mocked)
    assert pcr.deliver_pending()['retried'] == 1
    assert [call.args[1].id for call in mocked.call_args_list] == [first.id, unrelated.id]
    mocked.reset_mock()
    assert pcr.deliver_pending()['sent'] == 0
    mocked.assert_not_called()
    first.next_attempt_at = None
    db.session.commit()
    mocked.side_effect = None
    mocked.return_value = 'ok'
    assert pcr.deliver_pending()['sent'] == 1
    assert pcr.deliver_pending()['sent'] == 1
    assert [call.args[1].id for call in mocked.call_args_list] == [first.id, second.id]


def test_pcr_reconciliation_replays_original_operations_in_order(client, monkeypatch):
    monkeypatch.setenv('PCR_ENABLED', '1')
    sign_in(client, 'review-pcr', Permission.ADMIN)
    incident = Incident(location='Job reconciliation')
    db.session.add(incident)
    db.session.flush()
    initial = pcr.enqueue_job_update(incident)
    initial.status = OutboxEvent.STATUS_PUBLISHED
    arrived = pcr.enqueue_status_event(
        incident, Response.STATUS_ARRIVED_DESTINATION, datetime.utcnow())
    assert len(arrived.idempotency_key) <= OutboxEvent.idempotency_key.type.length
    assert '-ARRIVED_DESTINATION' in arrived.payload()['event_id']
    arrived.status = OutboxEvent.STATUS_PUBLISHED
    cancelled = pcr.enqueue_cancel(incident, 'Stand down', datetime.utcnow())
    cancelled.status = OutboxEvent.STATUS_FAILED
    cancelled.retry_count = 1
    later = pcr.enqueue_job_update(incident)
    later.retry_count = 2
    later.next_attempt_at = datetime.utcnow() + timedelta(hours=1)
    job_id = PcrJob.query.filter_by(incident_id=incident.id).one().cad_job_id
    incident_id = incident.id
    db.session.commit()
    original = [(event.id, event.event_type, event.payload(), event.idempotency_key)
                for event in (initial, arrived, cancelled, later)]
    retry_at = later.next_attempt_at
    reply = Mock()
    reply.json.return_value = {'jobs': [{'cad_job_id': job_id, 'last_seq': 1}]}
    request_mock = Mock(return_value=reply)
    monkeypatch.setattr(pcr, '_request', request_mock)
    response = client.post('/api/core/integrations/pcr/reconcile')
    assert response.status_code == 200, response.json
    assert response.json['resent'] == 1
    assert response.json['gaps'] == []
    db.session.remove()
    events = OutboxEvent.query.filter_by(incident_id=incident_id).order_by(
        OutboxEvent.id).all()
    assert [(event.id, event.event_type, event.payload(), event.idempotency_key)
            for event in events] == original
    assert events[0].status == OutboxEvent.STATUS_PUBLISHED
    assert all(event.status == OutboxEvent.STATUS_PENDING for event in events[1:])
    assert events[2].retry_count == 0
    assert (events[3].retry_count, events[3].next_attempt_at) == (2, retry_at)
    assert PcrJob.query.filter_by(incident_id=incident_id).one().seq == 4

    request_mock.reset_mock()
    reply.status_code, reply.content = 200, b''
    assert pcr.deliver_pending()['sent'] == 1
    assert pcr.deliver_pending()['sent'] == 1
    assert pcr.deliver_pending()['sent'] == 0
    assert [(call.args[2], call.args[3], call.kwargs['idempotency_key'])
            for call in request_mock.call_args_list] == [
                (f'/jobs/{job_id}/events', original[1][2], original[1][3]),
                (f'/jobs/{job_id}/cancel', original[2][2], original[2][3]),
            ]


def test_pcr_reconciliation_reports_unavailable_original_operations(monkeypatch):
    monkeypatch.setenv('PCR_ENABLED', '1')
    incident = Incident(location='Incomplete PCR history')
    db.session.add(incident)
    db.session.flush()
    first = pcr.enqueue_job_update(incident)
    first.status = OutboxEvent.STATUS_PUBLISHED
    pcr.enqueue_cancel(incident, 'Cancelled before retention', datetime.utcnow())
    job = PcrJob.query.filter_by(incident_id=incident.id).one()
    operations = OutboxEvent.query.filter_by(incident_id=incident.id)
    operations.filter_by(event_type=pcr.EVT_CANCEL).delete()
    db.session.commit()
    remote = {'cad_job_id': job.cad_job_id, 'last_seq': 0}
    reply = Mock()
    reply.json.return_value = {'jobs': [remote]}
    monkeypatch.setattr(pcr, '_request', Mock(return_value=reply))

    assert pcr.reconcile() == {
        'resent': 0, 'gaps': [{'cad_job_id': job.cad_job_id,
                               'remote_seq': 0, 'local_seq': 2}]}
    assert job.seq == 2
    assert first.status == OutboxEvent.STATUS_PUBLISHED
    assert operations.count() == 1


def test_pcr_failed_operation_blocks_later_delivery(file_app, monkeypatch):
    monkeypatch.setenv('PCR_ENABLED', '1')
    with file_app.app_context():
        incident = Incident(location='Failed PCR operation')
        db.session.add(incident)
        db.session.flush()
        failed = pcr.enqueue_job_update(incident)
        failed.status = OutboxEvent.STATUS_FAILED
        pcr.enqueue_cancel(incident, 'Stand down', datetime.utcnow())
        db.session.commit()

        request = Mock()
        monkeypatch.setattr(pcr, '_request', request)
        assert pcr.deliver_pending()['sent'] == 0
        request.assert_not_called()


def test_report_exports_protect_spreadsheet_cells(client):
    sign_in(client, 'review-reports', Permission.VIEW_REPORTS | Permission.VIEW_INCIDENTS)
    incident = Incident(location='  =1+1', caller='+123',
                        callback_number='-012345', description='@test')
    db.session.add(incident)
    db.session.commit()
    for path, columns in (
        ('/api/core/incidents.csv', ('location', 'caller', 'callback_number', 'description')),
        ('/api/reports/reports/incidents/csv', ('Location', 'Caller', 'Callback Number', 'Description')),
    ):
        response = client.get(path)
        assert response.status_code == 200, response.get_data(as_text=True)
        rows = csv.DictReader(io.StringIO(response.get_data(as_text=True)))
        row = next(r for r in rows if r[columns[0]] == "'  =1+1")
        assert [row[column] for column in columns] == ["'  =1+1", "'+123", "'-012345", "'@test"]


def test_upgrade_populated_sqlite_database(tmp_path):
    dsn = f'sqlite:///{tmp_path / "legacy.db"}'
    engine = create_engine(dsn)
    with engine.begin() as conn:
        conn.execute(text('''CREATE TABLE incidents (
            id INTEGER PRIMARY KEY, incident_number VARCHAR(20), incident_type_id INTEGER,
            priority INTEGER, status VARCHAR(20), type_text VARCHAR(50), location VARCHAR(200),
            location_id VARCHAR(50), latitude FLOAT, longitude FLOAT, caller VARCHAR(100),
            callback_number VARCHAR(20), description TEXT, ampds_code VARCHAR(20),
            ampds_data TEXT, resolution TEXT, created_at TIMESTAMP, updated_at TIMESTAMP,
            created_by_id INTEGER, updated_by_id INTEGER)'''))
        conn.execute(text('''INSERT INTO incidents (id, status, location, updated_at)
            VALUES (1, 'closed', 'Closed Case', '2026-12-01 00:00:00'),
            (2, 'open', 'Open Case', '2026-12-01 01:00:00'),
            (3, 'pending', 'Pending Case', '2026-12-01 02:00:00')'''))
        conn.execute(text('''CREATE TABLE roles (
            id INTEGER PRIMARY KEY, name VARCHAR(64), permissions INTEGER)'''))
        previous_dispatcher = (
            Permission.VIEW_INCIDENTS | Permission.CREATE_INCIDENTS |
            Permission.UPDATE_INCIDENTS | Permission.VIEW_UNITS | Permission.VIEW_LOCATIONS
        )
        conn.execute(text("INSERT INTO roles VALUES (1, 'dispatcher', :permissions), "
                          "(2, 'custom-dispatcher', :custom)"),
                     {'permissions': previous_dispatcher, 'custom': Permission.VIEW_INCIDENTS})
    engine.dispose()
    config = {'TESTING': True, 'SQLALCHEMY_DATABASE_URI': dsn,
              'DISABLE_BACKGROUND_TASKS': True, 'WTF_CSRF_ENABLED': False}
    upgraded = create_app(config)
    with upgraded.app_context():
        rows = Incident.query.order_by(Incident.id).all()
        assert [r.lifecycle_status for r in rows] == ['CLOSED', 'NEW', 'PENDING']
        assert [r.location for r in rows] == ['Closed Case', 'Open Case', 'Pending Case']
        assert rows[0].closed_at == datetime(2026, 12, 1)
        uuids = {UUID(row.incident_uuid) for row in rows}
        assert len(uuids) == 3
        assert all(row.row_version == 1 and row.owning_application == 'MAIN' for row in rows)
        indexes = {i['name']: i for i in inspect(db.engine).get_indexes('incidents')}
        assert indexes['ix_incidents_incident_uuid']['unique']
        assert Role.query.filter_by(name='dispatcher').one().has_permission(
            Permission.ASSIGN_UNITS | Permission.CLOSE_INCIDENT)
        assert Role.query.filter_by(name='custom-dispatcher').one().permissions == Permission.VIEW_INCIDENTS

    restarted = create_app(config)
    with restarted.app_context():
        assert {UUID(row.incident_uuid) for row in Incident.query.all()} == uuids


@pytest.fixture
def file_app(tmp_path):
    return create_app({
        'TESTING': True, 'DISABLE_BACKGROUND_TASKS': True,
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tmp_path / "cad.db"}',
    })


def test_two_operators_can_route_an_intake_only_once(file_app):
    with file_app.app_context():
        intake = Intake(location_text='Loading bay')
        db.session.add(intake)
        db.session.commit()
        intake_id = intake.id
        # Concurrent requests need their own physical SQLite connection.
        with db.engine.connect() as first, db.engine.connect() as second:
            assert first.connection.driver_connection is not second.connection.driver_connection

    start = Barrier(2)

    def route():
        with file_app.app_context():
            start.wait(timeout=5)
            try:
                _, incident = service.route_intake(intake_id, 'MAIN', actor=None)
                db.session.commit()
                return incident.id
            except service.ConflictError:
                db.session.rollback()
                return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: route(), range(2)))

    with file_app.app_context():
        incident = Incident.query.one()
        assert results.count(incident.id) == results.count(None) == 1
        intake = db.session.get(Intake, intake_id)
        assert (intake.incident_id, intake.state, intake.row_version) == (
            incident.id, Intake.STATE_ROUTED, 2)


def test_replacement_assignment_refreshes_incident_after_cancellation(file_app):
    with file_app.app_context():
        incident = Incident(location='Loading bay')
        original = Unit(name='Original', active=True)
        replacement = Unit(name='Replacement', active=True)
        db.session.add_all([incident, original, replacement])
        db.session.flush()
        incident_id, replacement_id = incident.id, replacement.id
        response = service.assign_unit(incident_id, original.id, actor=None)
        response_id = response.id
        db.session.commit()

    read_assignment = Event()
    cancellation_committed = Event()

    def assign():
        with file_app.app_context():
            cached = db.session.get(Incident, incident_id)
            assert cached.lifecycle_status == 'ASSIGNED'
            read_assignment.set()
            assert cancellation_committed.wait(timeout=5)
            response = service.assign_unit(incident_id, replacement_id, actor=None)
            db.session.commit()
            return response.id

    with ThreadPoolExecutor(max_workers=1) as workers:
        assignment = workers.submit(assign)
        assert read_assignment.wait(timeout=5)
        with file_app.app_context():
            response = service.update_response_status(
                response_id, Response.STATUS_CANCELLED, actor=None)
            db.session.commit()
            assert response.incident.lifecycle_status == 'PENDING'
        cancellation_committed.set()
        replacement_response_id = assignment.result(timeout=5)

    with file_app.app_context():
        response = db.session.get(Response, replacement_response_id)
        assert response.status == Response.STATUS_ASSIGNED
        assert response.incident.lifecycle_status == 'ASSIGNED'


def test_pcr_status_enqueue_during_reconciliation_uses_next_sequence(file_app, monkeypatch):
    monkeypatch.setenv('PCR_ENABLED', '1')
    with file_app.app_context():
        incident = Incident(location='PCR concurrency')
        db.session.add(incident)
        db.session.flush()
        incident_id = incident.id
        first = pcr.enqueue_job_update(incident)
        first.status = OutboxEvent.STATUS_PUBLISHED
        job_id = PcrJob.query.one().cad_job_id
        db.session.commit()

    reply = Mock()
    reply.json.return_value = {'jobs': [{'cad_job_id': job_id, 'last_seq': 0}]}
    monkeypatch.setattr(pcr, '_request', Mock(return_value=reply))
    read_job = Event()
    reconcile_staged = Event()
    reconcile = pcr._reconcile

    def signal_after_requeue(cfg, session):
        result = reconcile(cfg, session)
        session.flush()
        reconcile_staged.set()
        return result

    monkeypatch.setattr(pcr, '_reconcile', signal_after_requeue)

    def progress():
        with file_app.app_context():
            incident = db.session.get(Incident, incident_id)
            cached = PcrJob.query.one()
            assert cached.seq == 1
            read_job.set()
            assert reconcile_staged.wait(timeout=5)
            event = pcr.enqueue_status_event(
                incident, Response.STATUS_EN_ROUTE, datetime.utcnow())
            db.session.commit()
            return event.payload()['seq']

    with ThreadPoolExecutor(max_workers=1) as workers:
        progression = workers.submit(progress)
        assert read_job.wait(timeout=5)
        with file_app.app_context():
            assert pcr.reconcile() == {'resent': 1, 'gaps': []}
        assert progression.result(timeout=5) == 2

    with file_app.app_context():
        assert PcrJob.query.one().seq == 2
        events = OutboxEvent.query.order_by(OutboxEvent.id).all()
        assert [(event.event_type, event.payload()['seq']) for event in events] == [
            (pcr.EVT_JOB_UPDATE, 1), (pcr.EVT_STATUS, 2),
        ]


def test_pcr_enqueue_advances_latest_sequence_with_cached_job(file_app, monkeypatch):
    monkeypatch.setenv('PCR_ENABLED', '1')
    with file_app.app_context():
        incident = Incident(location='PCR sequence allocation')
        db.session.add(incident)
        db.session.flush()
        incident_id = incident.id
        pcr.enqueue_job_update(incident)
        db.session.commit()

        cached_job = PcrJob.query.one()
        assert cached_job.seq == 1
        with file_app.app_context():
            pcr.enqueue_job_update(db.session.get(Incident, incident_id))
            db.session.commit()
        assert cached_job.seq == 1

        event = pcr.enqueue_status_event(
            incident, Response.STATUS_DISPATCHED, datetime.utcnow())
        db.session.commit()
        assert event.payload()['seq'] == cached_job.seq == 3
        assert [row.payload()['seq'] for row in OutboxEvent.query.order_by(
            OutboxEvent.id)] == [1, 2, 3]


def test_pcr_delivery_waits_for_replay_commit(file_app, monkeypatch):
    monkeypatch.setenv('PCR_ENABLED', '1')
    with file_app.app_context():
        incident = Incident(location='PCR replay ordering')
        db.session.add(incident)
        db.session.flush()
        update = pcr.enqueue_job_update(incident)
        update.status = OutboxEvent.STATUS_PUBLISHED
        pcr.enqueue_cancel(incident, 'Stand down', datetime.utcnow())
        cad_job_id = PcrJob.query.one().cad_job_id
        db.session.commit()

    replay_staged = Event()
    allow_commit = Event()
    delivery_started = Event()
    first_send = Event()
    delivered_sequences = []
    reconcile = pcr._reconcile

    def hold_replay_before_commit(cfg, session):
        result = reconcile(cfg, session)
        session.flush()
        replay_staged.set()
        assert allow_commit.wait(timeout=5)
        return result

    def request(cfg, method, path, body, **kwargs):
        reply = Mock(status_code=200, content=b'')
        if method == 'GET':
            reply.json.return_value = {'jobs': [{'cad_job_id': cad_job_id, 'last_seq': 0}]}
        else:
            delivered_sequences.append(body['seq'])
            first_send.set()
        return reply

    monkeypatch.setattr(pcr, '_reconcile', hold_replay_before_commit)
    monkeypatch.setattr(pcr, '_request', request)

    def requeue():
        with file_app.app_context():
            return pcr.reconcile()

    def deliver():
        with file_app.app_context():
            delivery_started.set()
            return pcr.deliver_pending()

    with ThreadPoolExecutor(max_workers=2) as workers:
        replay = workers.submit(requeue)
        try:
            assert replay_staged.wait(timeout=5)
            delivery = workers.submit(deliver)
            assert delivery_started.wait(timeout=5)
            assert not first_send.wait(timeout=0.25)
        finally:
            allow_commit.set()
        assert replay.result(timeout=5) == {'resent': 1, 'gaps': []}
        assert delivery.result(timeout=5)['sent'] == 1

    assert deliver()['sent'] == 1
    assert delivered_sequences == [1, 2]
