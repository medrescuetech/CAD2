"""Incident map: coordinate parsing, audited pin correction, reference points."""
import json

import pytest

from core import geo, service
from core.models import (ChronologyEntry, EventLocation, EventLocationPack,
                         EventWorkspace)
from extensions import db
from models import Incident, Location, User


def _login(app):
    client = app.test_client()
    client.post('/auth/login', data={'username': 'admin', 'password': 'admin'},
                follow_redirects=True)
    return client


def _incident(**kw):
    inc = Incident(location=kw.pop('location', 'Map test location'), **kw)
    db.session.add(inc)
    db.session.commit()
    return inc


@pytest.mark.parametrize('text,expected', [
    ('-31.9523, 115.8613', (-31.9523, 115.8613)),
    ('-31.9523 115.8613', (-31.9523, 115.8613)),
    ('31.9523 S, 115.8613 E', (-31.9523, 115.8613)),
    ("31°57'08.3\"S 115°51'40.7\"E", (-31.952306, 115.861306)),
    ("S31°57'08.3\" E115°51'40.7\"", (-31.952306, 115.861306)),
    ("31°57.138'S 115°51.678'E", (-31.9523, 115.8613)),
    ('115.8613 E, 31.9523 S', (-31.9523, 115.8613)),
    ('.5, -.25', (0.5, -0.25)),
    ('\u221231.9523, 115.8613', (-31.9523, 115.8613)),
    ('31\u201357\u201308.3 S, 115\u201351\u201340.7 E', (-31.952306, 115.861306)),
    ('-31-57-08.3, 115-51-40.7', (-31.952306, 115.861306)),
    ('-0-30, -0 15', (-0.5, -0.25)),
])
def test_parse_formats(text, expected):
    lat, lon = geo.parse(text)
    assert lat == pytest.approx(expected[0], abs=1e-5)
    assert lon == pytest.approx(expected[1], abs=1e-5)


@pytest.mark.parametrize('text', ['', 'nowhere', '95, 10', '10, 200',
                                  "31°75'S 115°E", '1, 2, 3',
                                  '31 S, 32 S', '10 E, 20 W'])
def test_parse_rejects_invalid(text):
    with pytest.raises(geo.CoordinateError):
        geo.parse(text)


def test_formats_round_trip():
    f = geo.formats(-31.952306, 115.861306)
    assert f['decimal'] == '-31.952306, 115.861306'
    assert f['dms'] == "31°57'08.3\"S 115°51'40.7\"E"
    assert geo.parse(f['dms']) == pytest.approx((-31.952306, 115.861306), abs=1e-4)
    assert geo.parse(f['ddm']) == pytest.approx((-31.952306, 115.861306), abs=1e-4)
    assert geo.formats(None, None) is None


def test_pin_correction_is_audited_and_versioned(app):
    with app.app_context():
        inc = _incident(latitude=-31.95, longitude=115.86)
        client = _login(app)
        version = inc.row_version

        r = client.post(f'/api/core/incidents/{inc.id}/coordinates', json={
            'row_version': version, 'coordinates': "31°57'08.3\"S 115°51'40.7\"E",
            'source': 'map_pin', 'accuracy_m': 15})
        assert r.status_code == 200, r.json
        body = r.json['incident']
        assert body['latitude'] == pytest.approx(-31.952306, abs=1e-5)
        assert body['coordinate_source'] == 'map_pin'
        assert body['coordinate_accuracy_m'] == 15
        assert body['row_version'] == version + 1
        assert body['coordinate_formats']['dms'].startswith("31°57'08.3\"S")

        entries = ChronologyEntry.query.filter_by(
            incident_id=inc.id, action_type='field_changed').all()
        payloads = {json.loads(e.payload_json)['field']: json.loads(e.payload_json)
                    for e in entries}
        assert {'latitude', 'longitude', 'coordinate_source',
                'coordinate_accuracy_m'} <= payloads.keys()
        assert payloads['latitude']['before'] == -31.95
        assert payloads['latitude']['after'] == pytest.approx(-31.952306, abs=1e-5)
        assert len({e.correlation_id for e in entries}) == 1

        stale = client.post(f'/api/core/incidents/{inc.id}/coordinates', json={
            'row_version': version, 'latitude': -32, 'longitude': 116})
        assert stale.status_code == 409

        cleared = client.post(f'/api/core/incidents/{inc.id}/coordinates', json={
            'row_version': version + 1, 'clear': True})
        assert cleared.status_code == 200, cleared.json
        assert cleared.json['incident']['latitude'] is None
        assert cleared.json['incident']['coordinate_source'] is None
        assert cleared.json['incident']['coordinate_formats'] is None


def test_pin_validation_errors(app):
    with app.app_context():
        inc = _incident()
        client = _login(app)
        url = f'/api/core/incidents/{inc.id}/coordinates'
        assert client.post(url, json={'coordinates': '1, 2'}).status_code == 400
        assert client.post(url, json={'row_version': 1}).status_code == 400
        r = client.post(url, json={'row_version': 1, 'coordinates': '91, 0'})
        assert r.status_code == 400 and 'Latitude' in r.json['message']
        r = client.post(url, json={'row_version': 1, 'coordinates': '1, 2',
                                   'source': 'avl'})
        assert r.status_code == 400
        r = client.post(url, json={'row_version': 1, 'coordinates': '1, 2',
                                   'accuracy_m': -5})
        assert r.status_code == 400
        assert db.session.get(Incident, inc.id).latitude is None


def test_patch_validates_coordinates(app):
    with app.app_context():
        inc = _incident()
        client = _login(app)
        r = client.patch(f'/api/core/incidents/{inc.id}',
                         json={'row_version': 1, 'latitude': -31.9})
        assert r.status_code == 400
        r = client.patch(f'/api/core/incidents/{inc.id}',
                         json={'row_version': 1, 'latitude': 'abc', 'longitude': 1})
        assert r.status_code == 400
        r = client.patch(f'/api/core/incidents/{inc.id}',
                         json={'row_version': 1, 'latitude': '-31.9',
                               'longitude': '115.8'})
        assert r.status_code == 200, r.json
        assert r.json['incident']['latitude'] == -31.9


def test_closed_incident_pin_is_immutable(app):
    with app.app_context():
        inc = _incident()
        inc.lifecycle_status = 'CLOSED'
        db.session.commit()
        admin = User.query.filter_by(username='admin').first()
        with pytest.raises(service.ConflictError):
            service.set_incident_coordinates(
                inc.id, actor=admin, expected_version=inc.row_version,
                coordinates='1, 2')


def test_geo_parse_endpoint(app):
    with app.app_context():
        client = _login(app)
        r = client.get('/api/core/geo/parse', query_string={'q': '31.9523 S 115.8613 E'})
        assert r.status_code == 200
        assert r.json['latitude'] == pytest.approx(-31.9523)
        assert 'dms' in r.json['formats']
        assert client.get('/api/core/geo/parse?q=bad').status_code == 400


def test_reference_locations(app):
    with app.app_context():
        ws = EventWorkspace(code='MAPREF', name='Map ref event',
                            status=EventWorkspace.STATUS_ACTIVE)
        db.session.add(ws)
        db.session.flush()
        pack = EventLocationPack(event_workspace_id=ws.id, version=1,
                                 status=EventLocationPack.STATUS_ACTIVE)
        db.session.add(pack)
        db.session.flush()
        db.session.add_all([
            EventLocation(pack_id=pack.id, event_workspace_id=ws.id,
                          location_name='First Aid Tent', location_key='FAT',
                          map_reference='B4', latitude=-31.95, longitude=115.86),
            EventLocation(pack_id=pack.id, event_workspace_id=ws.id,
                          location_name='No coords', location_key='NC'),
            Location(name='Royal Perth Hospital', latitude=-31.954,
                     longitude=115.866, type='hospital'),
        ])
        db.session.commit()
        client = _login(app)
        r = client.get('/api/core/map/reference-locations')
        assert r.status_code == 200
        names = {p['name']: p for p in r.json['locations']}
        assert names['First Aid Tent']['map_reference'] == 'B4'
        assert names['First Aid Tent']['kind'] == 'event_location'
        assert 'No coords' not in names
        assert names['Royal Perth Hospital']['kind'] == 'location'
        r = client.get('/api/core/map/reference-locations',
                       query_string={'event_workspace_id': ws.id,
                                     'include_register': 0})
        assert {p['name'] for p in r.json['locations']} == {'First Aid Tent'}


def test_cad_main_map_settings(app, monkeypatch):
    with app.app_context():
        client = _login(app)
        monkeypatch.delenv('CAD_MAP_ENABLED', raising=False)
        page = client.get('/cad-main').get_data(as_text=True)
        assert 'id="cadMap"' in page and 'tile.openstreetmap.org' in page
        assert 'id="pinInput"' in page

        monkeypatch.setenv('CAD_MAP_TILE_URL', 'https://tiles.internal/{z}/{x}/{y}.png')
        monkeypatch.setenv('CAD_MAP_DEFAULT_CENTER', '-31.95,115.86')
        page = client.get('/cad-main').get_data(as_text=True)
        assert 'tiles.internal' in page and '-31.95' in page

        monkeypatch.setenv('CAD_MAP_ENABLED', '0')
        page = client.get('/cad-main').get_data(as_text=True)
        assert 'id="cadMap"' not in page and 'leaflet' not in page
        assert 'id="pinInput"' in page
