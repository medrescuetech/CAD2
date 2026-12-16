"""Major-incident workspace (design section 15)."""
import json
import uuid

import pytest

from extensions import db
from models import Incident, Role, Unit, User
from core import chronology, major_incident as mi_service, service
from core.chronology import ChronologyAction as CA
from core.models import Intake, MajorIncident, Response
from tests.utils.http import login


def _admin():
    return User.query.filter_by(username='admin').first()


def _incident(lat=-31.95, lon=115.86, location='1 Major St'):
    inc = Incident(location=location, description='bus crash',
                   latitude=lat, longitude=lon)
    db.session.add(inc)
    db.session.commit()
    return inc


def _units(n, prefix='MI'):
    tag = uuid.uuid4().hex[:6]
    units = [Unit(name=f'{prefix}-{tag}-{i}', active=True) for i in range(n)]
    db.session.add_all(units)
    db.session.commit()
    return units


def _actions(incident_id):
    return [e.action_type for e in chronology.history(incident_id)]


def _activate(admin, **kw):
    inc = _incident(**kw)
    mi = mi_service.activate(inc.id, admin, name='Bus crash',
                             coordination_channel='MI-OPS 1',
                             reason='Multiple casualties')
    db.session.commit()
    return inc, mi


@pytest.mark.e2e
def test_activation_roles_and_locations(app):
    with app.app_context():
        admin = _admin()
        inc, mi = _activate(admin)
        assert mi.status == MajorIncident.STATUS_ACTIVE
        assert mi.coordination_channel == 'MI-OPS 1'
        assert (mi.area_latitude, mi.area_longitude) == (-31.95, 115.86)
        with pytest.raises(service.ConflictError):
            mi_service.activate(inc.id, admin)

        first = mi_service.assign_role(mi.id, 'INCIDENT_CONTROLLER', 'Smith', admin,
                                       agency='Ambulance')
        second = mi_service.assign_role(mi.id, 'INCIDENT_CONTROLLER', 'Jones', admin)
        liaison1 = mi_service.assign_role(mi.id, 'LIAISON', 'Police liaison', admin)
        liaison2 = mi_service.assign_role(mi.id, 'LIAISON', 'Fire liaison', admin)
        db.session.commit()
        assert first.relieved_at is not None and second.relieved_at is None
        assert liaison1.relieved_at is None and liaison2.relieved_at is None
        with pytest.raises(service.CoreError):
            mi_service.assign_role(mi.id, 'OTHER', 'X', admin)
        with pytest.raises(service.CoreError):
            mi_service.assign_role(mi.id, 'BOSS', 'X', admin)

        mi_service.set_location(mi.id, 'INCIDENT_AREA', 'Crash site', admin,
                                latitude=-31.95, longitude=115.86, radius_m=500)
        staging = mi_service.set_location(mi.id, 'STAGING_AREA', 'Car park B', admin,
                                          latitude=-31.951, longitude=115.861)
        area2 = mi_service.set_location(mi.id, 'INCIDENT_AREA', 'Wider area', admin,
                                        latitude=-31.95, longitude=115.86,
                                        radius_m=1000)
        db.session.commit()
        ws = mi_service.workspace(mi.id)
        active_areas = [l for l in ws['locations']
                        if l['kind'] == 'INCIDENT_AREA' and l['active']]
        assert [l['id'] for l in active_areas] == [area2.id]
        assert ws['major_incident']['area']['radius_m'] == 1000
        assert staging.active
        with pytest.raises(service.CoreError):
            mi_service.set_location(mi.id, 'INCIDENT_AREA', 'No radius', admin,
                                    latitude=1, longitude=1)
        with pytest.raises(service.CoreError):
            mi_service.set_location(mi.id, 'STAGING_AREA', 'Bad', admin,
                                    latitude=95, longitude=1)

        actions = _actions(inc.id)
        assert CA.MAJOR_ACTIVATED in actions
        assert actions.count(CA.MAJOR_ROLE_ASSIGNED) == 4
        assert actions.count(CA.MAJOR_ROLE_RELIEVED) == 1
        assert actions.count(CA.MAJOR_LOCATION_SET) == 3
        assert actions.count(CA.MAJOR_LOCATION_CLOSED) == 1
        assert chronology.verify_chain(inc.id)


@pytest.mark.e2e
def test_activation_requires_main_owned_open_incident(app):
    with app.app_context():
        admin = _admin()
        inc = _incident()
        inc.owning_application = 'EVENT'
        db.session.commit()
        with pytest.raises(service.ConflictError):
            mi_service.activate(inc.id, admin)
        inc.owning_application = 'MAIN'
        inc.lifecycle_status = 'CLOSED'
        db.session.commit()
        with pytest.raises(service.ConflictError):
            mi_service.activate(inc.id, admin)


@pytest.mark.e2e
def test_bulk_transfer_logs_each_unit_and_is_atomic(app):
    with app.app_context():
        admin = _admin()
        inc, mi = _activate(admin)
        u1, u2, u3 = _units(3)
        other = _incident(location='Other job')
        service.assign_unit(other.id, u3.id, admin)
        db.session.commit()

        with pytest.raises(service.ConflictError) as exc:
            mi_service.transfer_units(mi.id, [u1.id, u2.id, u3.id], admin)
        assert 'release from other incidents' in str(exc.value)
        db.session.rollback()
        assert Response.query.filter_by(incident_id=inc.id).count() == 0

        with pytest.raises(service.CoreError):
            mi_service.transfer_units(mi.id, [u1.id, u2.id, u3.id], admin,
                                      release_other=True)
        db.session.rollback()

        responses = mi_service.transfer_units(
            mi.id, [u1.id, u2.id, u3.id], admin, release_other=True,
            reason='Redeployed to MI')
        db.session.commit()
        assert len(responses) == 3
        assert all(r.incident_id == inc.id for r in responses)
        old = Response.query.filter_by(incident_id=other.id, unit_id=u3.id).one()
        assert old.status in Response.TERMINAL_STATES
        actions = _actions(inc.id)
        assert actions.count(CA.UNIT_ASSIGNED) == 3
        assert actions.count(CA.MAJOR_UNITS_TRANSFERRED) == 1

        with pytest.raises(service.ConflictError):
            mi_service.transfer_units(mi.id, [u1.id], admin)


def _dispatcher():
    tag = uuid.uuid4().hex[:6]
    role = Role(name=f'dispatcher-{tag}', permissions=0x0400 | 0x0010)
    user = User(username=f'disp-{tag}', email=f'{tag}@x.test', role=role)
    user.set_password('pw')
    db.session.add_all([role, user])
    db.session.commit()
    return user


@pytest.mark.e2e
def test_committed_units_are_protected_with_authorised_override(app):
    with app.app_context():
        admin = _admin()
        inc, mi = _activate(admin)
        (unit,) = _units(1)
        mi_service.transfer_units(mi.id, [unit.id], admin)
        db.session.commit()
        assert [m.id for m in service.committed_major_incidents(unit.id)] == [mi.id]
        assert not service.committed_major_incidents(unit.id, inc.id)

        other = _incident(location='Cardiac arrest')
        with pytest.raises(service.ConflictError) as exc:
            service.assign_unit(other.id, unit.id, admin)
        assert 'committed to major incident' in str(exc.value)
        db.session.rollback()
        with pytest.raises(service.CoreError) as exc:
            service.assign_unit(other.id, unit.id, _dispatcher(),
                                override_reason='Closest unit')
        assert exc.value.status == 403
        db.session.rollback()

        service.assign_unit(other.id, unit.id, admin,
                            override_reason='Life threat nearby')
        db.session.commit()
        for iid in (inc.id, other.id):
            entries = [e for e in chronology.history(iid)
                       if e.action_type == CA.MAJOR_COMMITMENT_OVERRIDE]
            assert entries and 'Life threat nearby' in entries[-1].summary_text
            assert entries[-1].severity == 'warning'


@pytest.mark.e2e
def test_transfer_from_other_major_incident_requires_override(app):
    with app.app_context():
        admin = _admin()
        inc_a, mi_a = _activate(admin, location='MI A')
        inc_b, mi_b = _activate(admin, location='MI B')
        (unit,) = _units(1)
        mi_service.transfer_units(mi_a.id, [unit.id], admin)
        db.session.commit()

        with pytest.raises(service.ConflictError) as exc:
            mi_service.transfer_units(mi_b.id, [unit.id], admin,
                                      release_other=True, reason='Needed at B')
        assert 'override' in str(exc.value)
        db.session.rollback()

        dispatcher = _dispatcher()
        with pytest.raises(service.CoreError) as exc:
            mi_service.transfer_units(mi_b.id, [unit.id], dispatcher,
                                      release_other=True, reason='Needed at B',
                                      override_reason='Closest ALS')
        assert exc.value.status == 403
        db.session.rollback()

        mi_service.transfer_units(mi_b.id, [unit.id], admin, release_other=True,
                                  reason='Needed at B',
                                  override_reason='Closest ALS')
        db.session.commit()
        assert Response.query.filter_by(incident_id=inc_b.id,
                                        unit_id=unit.id).count() == 1
        assert CA.MAJOR_COMMITMENT_OVERRIDE in _actions(inc_b.id)


@pytest.mark.e2e
def test_communications_sitreps_and_resource_requests(app):
    with app.app_context():
        admin = _admin()
        inc, mi = _activate(admin)
        comm = mi_service.log_message(mi.id, 'COMMUNICATION', 'RADIO',
                                      'Arrived at staging', admin,
                                      source_ref='MI-OPS 1')
        sitrep = mi_service.log_message(mi.id, 'SITREP', 'UNIT',
                                        '12 patients, 3 trapped', admin,
                                        source_ref='IC')
        req = mi_service.log_message(mi.id, 'RESOURCE_REQUEST', 'PHONE',
                                     'Need more stretchers', admin,
                                     resource_type='Ambulance', quantity=4)
        db.session.commit()
        assert req.request_status == 'OPEN' and req.quantity == 4
        assert comm.request_status is None
        with pytest.raises(service.CoreError):
            mi_service.log_message(mi.id, 'RESOURCE_REQUEST', 'PHONE', 'x', admin)
        with pytest.raises(service.CoreError):
            mi_service.log_message(mi.id, 'COMMUNICATION', 'PIGEON', 'x', admin)

        mi_service.update_resource_request(req.id, 'ACKNOWLEDGED', admin)
        mi_service.update_resource_request(req.id, 'FULFILLED', admin, note='4 sent')
        db.session.commit()
        with pytest.raises(service.ConflictError):
            mi_service.update_resource_request(req.id, 'CANCELLED', admin)

        entries = chronology.history(inc.id)
        summaries = [e.summary_text for e in entries]
        assert any(s.startswith('[RADIO/MI-OPS 1 IN] Arrived') for s in summaries)
        assert any('SITREP: 12 patients' in s for s in summaries)
        assert any('Request 4 x Ambulance' in s for s in summaries)
        actions = [e.action_type for e in entries]
        assert CA.SITUATION_REPORT_ADDED in actions
        assert actions.count(CA.RESOURCE_REQUEST_UPDATED) == 2
        assert sitrep.id in [m['id'] for m in mi_service.workspace(mi.id)['messages']]


@pytest.mark.e2e
def test_casualty_counts(app):
    with app.app_context():
        admin = _admin()
        inc, mi = _activate(admin)
        version = mi.row_version
        mi_service.update_casualties(mi.id, {'immediate': 2, 'minor': 5}, admin)
        mi_service.update_casualties(mi.id, {'immediate': 1, 'uninjured': 10},
                                     admin, mode='add', note='Extra patient found')
        db.session.commit()
        data = mi.to_dict()
        assert data['casualties'] == {'immediate': 3, 'minor': 5, 'uninjured': 10}
        assert data['casualties_total'] == 8
        assert mi.row_version == version + 2
        with pytest.raises(service.CoreError):
            mi_service.update_casualties(mi.id, {'minor': -6}, admin, mode='add')
        with pytest.raises(service.CoreError):
            mi_service.update_casualties(mi.id, {'walking': 1}, admin)
        entry = [e for e in chronology.history(inc.id)
                 if e.action_type == CA.CASUALTY_COUNT_UPDATED][-1]
        payload = json.loads(entry.payload_json)
        assert payload['before'] == {'immediate': 2, 'minor': 5}
        assert payload['after']['immediate'] == 3


@pytest.mark.e2e
def test_pending_related_calls(app):
    with app.app_context():
        admin = _admin()
        inc, mi = _activate(admin, lat=-20.0, lon=130.0)
        mi_service.set_location(mi.id, 'INCIDENT_AREA', 'Area', admin,
                                latitude=-20.0, longitude=130.0, radius_m=1000)
        near = _incident(lat=-20.004, lon=130.0, location='Near')
        far = _incident(lat=-20.5, lon=130.0, location='Far')
        linked = _incident(lat=None, lon=None, location='Linked')
        service.link_incidents(inc.id, linked.id, 'related', admin)
        intake = service.create_intake({'location_text': 'Nearby caller'},
                                       actor=admin)
        intake.latitude, intake.longitude = -20.001, 130.001
        db.session.commit()
        calls = mi_service.pending_related_calls(mi.id)
        ids = {(c['type'], c['id']) for c in calls}
        assert ('incident', near.id) in ids
        assert ('incident', linked.id) in ids
        assert ('incident', far.id) not in ids
        assert ('intake', intake.id) in ids
        assert ('incident', inc.id) not in ids


@pytest.mark.e2e
def test_controlled_demobilisation_and_stand_down(app):
    with app.app_context():
        admin = _admin()
        inc, mi = _activate(admin)
        u1, u2 = _units(2)
        mi_service.transfer_units(mi.id, [u1.id, u2.id], admin)
        mi_service.assign_role(mi.id, 'INCIDENT_CONTROLLER', 'Smith', admin)
        mi_service.set_location(mi.id, 'STAGING_AREA', 'Car park', admin)
        req = mi_service.log_message(mi.id, 'RESOURCE_REQUEST', 'RADIO', 'More',
                                     admin, resource_type='Bus')
        db.session.commit()

        with pytest.raises(service.ConflictError):
            mi_service.demobilise_units(mi.id, [u1.id], admin)
        with pytest.raises(service.ConflictError):
            mi_service.stand_down(mi.id, admin)
        mi_service.start_demobilisation(mi.id, admin, reason='Scene clear')
        db.session.commit()
        with pytest.raises(service.ConflictError):
            mi_service.transfer_units(mi.id, _units(1), admin)
        db.session.rollback()

        results = mi_service.demobilise_units(mi.id, [u2.id], admin)
        db.session.commit()
        assert results[0]['sequence'] == 1 and results[0]['available'] is True
        assert db.session.get(Unit, u2.id).is_available
        with pytest.raises(service.ConflictError):
            mi_service.stand_down(mi.id, admin)
        db.session.rollback()
        results = mi_service.demobilise_units(mi.id, [u1.id], admin)
        db.session.commit()
        assert results[0]['sequence'] == 2

        with pytest.raises(service.ConflictError) as exc:
            mi_service.stand_down(mi.id, admin)
        assert 'resource request' in str(exc.value)
        db.session.rollback()
        mi_service.update_resource_request(req.id, 'CANCELLED', admin)
        mi_service.stand_down(mi.id, admin, note='All clear')
        db.session.commit()
        assert mi.status == MajorIncident.STATUS_STOOD_DOWN
        ws = mi_service.workspace(mi.id)
        assert all(not r['current'] for r in ws['roles'])
        assert all(not l['active'] for l in ws['locations'])
        assert not service.committed_major_incidents(u1.id)
        with pytest.raises(service.ConflictError):
            mi_service.log_message(mi.id, 'COMMUNICATION', 'RADIO', 'late', admin)
        actions = _actions(inc.id)
        assert actions.count(CA.MAJOR_UNIT_DEMOBILISED) == 2
        assert CA.MAJOR_STOOD_DOWN in actions
        assert chronology.verify_chain(inc.id)

        export = mi_service.export(mi.id)
        assert export['major_incident']['status'] == 'STOOD_DOWN'
        assert [e['action_type'] for e in export['chronology']] == actions


@pytest.mark.e2e
def test_major_incident_api(app, client):
    with app.app_context():
        inc = _incident(location='API MI')
        (unit,) = _units(1)
        inc_id, unit_id = inc.id, unit.id
    assert login(client, 'admin', 'admin') in (200, 302)
    r = client.post(f'/api/core/incidents/{inc_id}/major-incident',
                    json={'name': 'Train', 'coordination_channel': 'TAC 3'})
    assert r.status_code == 201, r.get_json()
    mi = r.get_json()['major_incident']
    r = client.post(f'/api/core/incidents/{inc_id}/major-incident', json={})
    assert r.status_code == 409

    r = client.patch(f"/api/core/major-incidents/{mi['id']}",
                     json={'coordination_channel': 'TAC 4'})
    assert r.status_code == 400
    r = client.patch(f"/api/core/major-incidents/{mi['id']}",
                     json={'coordination_channel': 'TAC 4',
                           'row_version': mi['row_version'] + 5})
    assert r.status_code == 409
    r = client.patch(f"/api/core/major-incidents/{mi['id']}",
                     json={'coordination_channel': 'TAC 4',
                           'row_version': mi['row_version']})
    assert r.status_code == 200
    assert r.get_json()['major_incident']['coordination_channel'] == 'TAC 4'

    base = f"/api/core/major-incidents/{mi['id']}"
    assert client.post(f'{base}/roles', json={
        'role': 'INCIDENT_CONTROLLER', 'holder_name': 'Lee'}).status_code == 201
    assert client.post(f'{base}/locations', json={
        'kind': 'CONTROL_POINT', 'name': 'Gate 2'}).status_code == 201
    assert client.post(f'{base}/units', json={'unit_ids': [unit_id]}).status_code == 201
    assert client.post(f'{base}/messages', json={
        'kind': 'SITREP', 'source': 'RADIO', 'text': 'Contained'}).status_code == 201
    assert client.post(f'{base}/casualties', json={
        'counts': {'minor': 3}}).status_code == 200
    assert client.post(f'{base}/casualties', json={
        'counts': {'bad': 3}}).status_code == 400
    ws = client.get(base).get_json()['workspace']
    assert ws['committed_units'] == 1
    assert ws['major_incident']['casualties'] == {'minor': 3}
    assert client.get(f'{base}/related-calls').status_code == 200
    assert client.get('/api/core/major-incidents').status_code == 200
    assert client.get(
        f'/api/core/incidents/{inc_id}/major-incident').get_json()[
            'major_incident']['id'] == mi['id']

    assert client.post(f'{base}/demobilisation', json={}).status_code == 200
    r = client.post(f'{base}/demobilise', json={'unit_ids': [unit_id]})
    assert r.status_code == 200 and r.get_json()['results'][0]['available']
    assert client.post(f'{base}/stand-down', json={}).status_code == 200

    r = client.get(f'{base}/export')
    assert r.status_code == 200
    assert 'attachment' in r.headers['Content-Disposition']
    body = json.loads(r.data)
    assert body['major_incident']['status'] == 'STOOD_DOWN'
    assert any(e['action_type'] == CA.MAJOR_STOOD_DOWN for e in body['chronology'])


@pytest.mark.e2e
def test_major_incident_pages(app, client):
    with app.app_context():
        admin = _admin()
        inc, mi = _activate(admin, location='Page MI')
        (unit,) = _units(1)
        mi_id, unit_id = mi.id, unit.id
    assert login(client, 'admin', 'admin') in (200, 302)
    r = client.get(f'/cad-main/major-incidents/{mi_id}')
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert f'data-mi-id="{mi_id}"' in html and 'Incident Controller' in html
    assert client.get('/cad-main/major-incidents/999999').status_code == 404
    assert 'majorCard' in client.get('/cad-main').get_data(as_text=True)
    units = client.get(f'/api/core/major-incidents/{mi_id}/candidate-units').get_json()['units']
    row = next(u for u in units if u['id'] == unit_id)
    assert row['committed_to'] == [] and not row['on_this_incident']


@pytest.mark.e2e
def test_related_calls_edge_cases(app):
    with app.app_context():
        admin = _admin()
        inc, mi = _activate(admin, lat=-25.0, lon=135.0)
        area = mi_service.set_location(mi.id, 'INCIDENT_AREA', 'Area', admin,
                                       latitude=-25.0, longitude=135.0,
                                       radius_m=1000)
        half = service.create_intake({'location_text': 'Lat only'}, actor=admin)
        half.latitude = -25.0
        near = service.create_intake({'location_text': 'Near'}, actor=admin)
        near.latitude, near.longitude = -25.001, 135.0
        db.session.commit()
        ids = {(c['type'], c['id']) for c in mi_service.pending_related_calls(mi.id)}
        assert ('intake', near.id) in ids and ('intake', half.id) not in ids
        assert not [c for c in mi_service.pending_related_calls(
            mi.id, include_intakes=False) if c['type'] == 'intake']

        mi_service.close_location(area.id, admin)
        db.session.commit()
        assert mi.to_dict()['area'] is None
        assert not mi_service.pending_related_calls(mi.id)


@pytest.mark.e2e
def test_parent_incident_guarded_while_major_open(app):
    with app.app_context():
        admin = _admin()
        inc, mi = _activate(admin)
        survivor = _incident(location='Survivor')
        assert 'major incident not stood down' in service.validate_closure(inc)
        with pytest.raises(service.ConflictError):
            service.cancel_as_duplicate(inc.id, survivor.id, admin)
        db.session.rollback()

        mi_service.start_demobilisation(mi.id, admin)
        db.session.commit()
        (unit,) = _units(1)
        with pytest.raises(service.ConflictError) as exc:
            service.assign_unit(inc.id, unit.id, admin)
        assert 'demobilising' in str(exc.value)
        db.session.rollback()

        mi_service.stand_down(mi.id, admin)
        db.session.commit()
        assert 'major incident not stood down' not in service.validate_closure(inc)
