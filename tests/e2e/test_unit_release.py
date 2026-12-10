import pytest
from datetime import datetime

from app import db
from core import service
from core.models import Response
from models import Incident, Unit, User
from tests.utils.http import login


def _admin():
    return User.query.filter_by(username='admin').first()


def _setup(unit_name, incidents=1):
    unit = Unit(name=unit_name, active=True)
    db.session.add(unit)
    incs = []
    for _ in range(incidents):
        inc = Incident(location='x', description='d')
        db.session.add(inc)
        db.session.commit()
        incs.append(inc)
    return unit, incs


@pytest.mark.e2e
def test_unit_status_follows_response_lifecycle(app):
    with app.app_context():
        admin = _admin()
        unit, (inc,) = _setup('U-REL-1')
        resp = service.assign_unit(inc.id, unit.id, actor=admin)
        db.session.commit()
        assert unit.status == 'assigned'
        for status, expected in ((Response.STATUS_DISPATCHED, 'assigned'),
                                 (Response.STATUS_EN_ROUTE, 'en_route'),
                                 (Response.STATUS_ARRIVED_SCENE, 'on_scene'),
                                 (Response.STATUS_CLEAR, 'available')):
            service.update_response_status(resp.id, status, actor=admin)
            db.session.commit()
            assert unit.status == expected, status


@pytest.mark.e2e
def test_unit_stays_busy_until_last_response_terminates(app):
    with app.app_context():
        admin = _admin()
        unit, (a, b) = _setup('U-REL-2', incidents=2)
        r1 = service.assign_unit(a.id, unit.id, actor=admin)
        r2 = service.assign_unit(b.id, unit.id, actor=admin)
        db.session.commit()
        service.update_response_status(r1.id, Response.STATUS_CANCELLED,
                                       actor=admin)
        db.session.commit()
        assert unit.status == 'assigned'
        assert a.lifecycle_status == 'PENDING'
        service.update_response_status(r2.id, Response.STATUS_DEALLOCATED,
                                       actor=admin)
        db.session.commit()
        assert unit.status == 'available'
        assert b.lifecycle_status == 'PENDING'


@pytest.mark.e2e
def test_out_of_service_is_preserved_on_release(app):
    with app.app_context():
        admin = _admin()
        unit, (inc,) = _setup('U-REL-3')
        resp = service.assign_unit(inc.id, unit.id, actor=admin)
        unit.status = 'out_of_service'
        db.session.commit()
        for status in (Response.STATUS_DISPATCHED, Response.STATUS_EN_ROUTE,
                       Response.STATUS_ARRIVED_SCENE, Response.STATUS_CLEAR):
            service.update_response_status(resp.id, status, actor=admin)
            db.session.commit()
            assert unit.status == 'out_of_service'
        with pytest.raises(service.ConflictError):
            service.assign_unit(inc.id, unit.id, actor=admin)


@pytest.mark.e2e
def test_duplicate_cancellation_releases_units(app):
    with app.app_context():
        admin = _admin()
        unit, (dup, survivor) = _setup('U-REL-4', incidents=2)
        resp = service.assign_unit(dup.id, unit.id, actor=admin)
        db.session.commit()
        service.cancel_as_duplicate(dup.id, survivor.id, actor=admin)
        db.session.commit()
        assert resp.status == Response.STATUS_CANCELLED
        assert unit.status == 'available'


@pytest.mark.e2e
def test_legacy_unit_endpoints_use_shared_core(app, client):
    with app.app_context():
        unit, (inc,) = _setup('U-REL-5')
        unit_id, inc_id = unit.id, inc.id
    assert login(client, 'admin', 'admin') in (200, 302)

    r = client.post('/api/units/assign',
                    json={'unit_id': unit_id, 'incident_id': inc_id})
    assert r.status_code == 200, r.get_data(as_text=True)
    response_id = r.get_json()['response_id']

    r = client.get(f'/unit/{unit_id}')
    assert r.status_code == 200
    assert b'U-REL-5' in r.data and b'ASSIGNED' in r.data

    r = client.post('/api/units/status',
                    json={'unit_id': unit_id, 'status': 'Available'})
    assert r.status_code == 409

    assert client.get('/monitor').status_code == 200

    today = datetime.utcnow().strftime('%Y-%m-%d')
    r = client.get(f'/api/reports/reports/daily/csv?date={today}')
    assert r.status_code == 200, r.get_data(as_text=True)
    assert 'U-REL-5' in r.get_data(as_text=True)

    r = client.get(f'/api/reports/daily-log-alt?date={today}')
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.mimetype == 'application/pdf'

    r = client.get(f'/api/reports/reports/incidents/{inc_id}/pdf')
    assert r.status_code == 200, r.get_data(as_text=True)[:300]

    r = client.post(f'/incident/{inc_id}/close', json={})
    assert r.status_code == 200, r.get_data(as_text=True)
    with app.app_context():
        assert db.session.get(Response, response_id).status in \
            Response.TERMINAL_STATES
        assert db.session.get(Unit, unit_id).status == 'available'
        assert db.session.get(Incident, inc_id).lifecycle_status == 'CLOSED'

    r = client.post('/api/units/status',
                    json={'unit_id': unit_id, 'status': 'Out of Service'})
    assert r.status_code == 200
    with app.app_context():
        assert db.session.get(Unit, unit_id).status == 'out_of_service'
