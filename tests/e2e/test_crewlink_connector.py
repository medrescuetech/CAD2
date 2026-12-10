"""Tests for CrewLink read-only API connector, roster sync, and PCR crew enrichment."""
import json

from core import crewlink, pcr, service
from core.models import CrewLinkRosterEntry, EventWorkspace
from extensions import db
from models import Unit, User


class _Resp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.content = json.dumps(self._payload).encode()

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f'HTTP {self.status_code}')

    def json(self):
        return self._payload


def _enable_crewlink(monkeypatch):
    monkeypatch.setenv('CREWLINK_ENABLED', '1')
    monkeypatch.setenv('CREWLINK_BASE_URL', 'https://crewlink.example.test')
    monkeypatch.setenv('CREWLINK_EMPLOYER', 'acme')
    monkeypatch.setenv('CREWLINK_API_TOKEN', 'clk_' + 'a' * 48)


SAMPLE_EVENT_DETAIL = {
    'event': {
        'id': 42,
        'ref_no': 'EVT-2026-042',
        'name': 'Perth City Marathon',
        'status': 'confirmed',
        'starts_at': '2026-12-10T00:00:00Z',
        'ends_at': '2026-12-10T10:00:00Z',
        'timezone': 'Australia/Perth',
        'client_name': 'WA Athletics',
        'site_first_aid_room': 'Gate 3 Medical Tent',
        'venue': {
            'id': 7,
            'name': 'Perth Arena',
            'address': '700 Wellington St',
        },
    },
    'teams': [
        {
            'id': 10,
            'name': 'EV-AMB-1',
            'positions': [
                {
                    'id': 101,
                    'position_type': 'Lead Paramedic',
                    'required_count': 1,
                    'assignments': [
                        {
                            'id': 501,
                            'status': 'confirmed',
                            'starts_at': '2026-12-10T00:00:00Z',
                            'ends_at': '2026-12-10T10:00:00Z',
                            'person': {
                                'id': 901,
                                'name': 'Pat Paramedic',
                                'email': 'pat@example.test',
                                'member_no': 'EMP-1042',
                                'phone': '0412345678',
                                'scope': {'name': 'Intensive Care Paramedic', 'rank': 80},
                                'qualifications': [{'code': 'HLTAID011', 'name': 'First Aid', 'status': 'valid'}],
                                'endorsements': [{'name': 'Emergency Driving', 'is_limiter': False, 'status': 'valid'}],
                            },
                        }
                    ],
                },
                {
                    'id': 102,
                    'position_type': 'Driver',
                    'required_count': 1,
                    'assignments': [
                        {
                            'id': 502,
                            'status': 'confirmed',
                            'starts_at': '2026-12-10T00:00:00Z',
                            'ends_at': '2026-12-10T10:00:00Z',
                            'person': {
                                'id': 902,
                                'name': 'Sam Driver',
                                'email': 'sam@example.test',
                                'member_no': 'EMP-1099',
                                'scope': {'name': 'Event First Aider', 'rank': 20},
                                'qualifications': [],
                                'endorsements': [],
                            },
                        }
                    ],
                },
            ],
        }
    ],
}


def test_crewlink_disabled_by_default(app, monkeypatch):
    monkeypatch.delenv('CREWLINK_ENABLED', raising=False)
    with app.app_context():
        assert crewlink.sync_events()['enabled'] is False
        assert crewlink.sync_event_roster('EVT-2026-042')['enabled'] is False
        summary = crewlink.status_summary()
        assert summary['enabled'] is False
        assert 'api_token' not in summary


def test_sync_events_and_roster_creates_workspace_units_and_pcr_crew(app, monkeypatch):
    _enable_crewlink(monkeypatch)
    monkeypatch.setenv('PCR_ENABLED', '1')
    monkeypatch.setenv('PCR_CLIENT', 'demo')
    monkeypatch.setenv('PCR_API_KEY', 'pcrk_k1_secret')

    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append((url, headers))
        if url.endswith('/events'):
            return _Resp(200, {'events': [SAMPLE_EVENT_DETAIL['event']]})
        if url.endswith('/events/EVT-2026-042'):
            return _Resp(200, SAMPLE_EVENT_DETAIL)
        if url.endswith('/employers/acme'):
            return _Resp(200, {'employer': {'slug': 'acme', 'name': 'Acme Medical'}})
        raise AssertionError(f'unexpected URL {url}')

    monkeypatch.setattr('core.crewlink.requests.get', fake_get)

    with app.app_context():
        health = crewlink.check_health()
        assert health['ok'] is True
        assert health['employer']['slug'] == 'acme'

        ev_res = crewlink.sync_events(status='confirmed')
        assert ev_res['created'] == 1
        assert ev_res['updated'] == 0
        ws = EventWorkspace.query.filter_by(code='EVT-2026-042').first()
        assert ws is not None
        assert ws.venue_name == 'Perth Arena'
        assert ws.command_location == 'Gate 3 Medical Tent'
        assert ws.status == EventWorkspace.STATUS_ACTIVE

        # Second sync updates idempotently
        ev_res2 = crewlink.sync_events(status='confirmed')
        assert ev_res2['created'] == 0
        assert ev_res2['updated'] == 1

        # Sync full event roster -> creates Unit EV-AMB-1 and 2 roster entries
        roster_res = crewlink.sync_event_roster('EVT-2026-042')
        assert roster_res['units_created'] == 1
        assert roster_res['roster_synced'] == 2
        assert roster_res['roster_removed'] == 0

        unit = Unit.query.filter_by(name='EV-AMB-1').first()
        assert unit is not None
        assert CrewLinkRosterEntry.query.filter_by(unit_id=unit.id).count() == 2

        # Dispatching EV-AMB-1 to an incident enriches PCR units[].crew & skill_set
        admin = User.query.filter_by(username='admin').first()
        intake = service.create_intake(
            {'location_text': 'Finish Chute', 'problem_text': 'Collapse near finish line',
             'event_workspace_id': ws.id},
            actor=admin,
        )
        db.session.commit()
        _, inc = service.route_intake(intake.id, ws.id, actor=admin)
        db.session.commit()
        service.assign_unit(inc.id, unit.id, actor=admin)
        db.session.commit()

        payload = pcr.job_payload(inc, seq=1)
        assert len(payload['units']) == 1
        pcr_unit = payload['units'][0]
        assert pcr_unit['callsign'] == 'EV-AMB-1'
        assert pcr_unit['skill_set'] == 'Intensive care paramedic'
        assert pcr_unit['crew'] == [
            {'role': 'Attendant', 'name': 'Pat Paramedic', 'employee_number': 'EMP-1042'},
            {'role': 'Driver', 'name': 'Sam Driver', 'employee_number': 'EMP-1099'},
        ]

        # Re-sync with one assignment removed deletes stale local entry
        reduced = json.loads(json.dumps(SAMPLE_EVENT_DETAIL))
        reduced['teams'][0]['positions'][1]['assignments'] = []
        monkeypatch.setattr(
            'core.crewlink.requests.get',
            lambda url, **kw: _Resp(200, reduced),
        )
        res_prune = crewlink.sync_event_roster('EVT-2026-042')
        assert res_prune['roster_synced'] == 1
        assert res_prune['roster_removed'] == 1
        assert CrewLinkRosterEntry.query.filter_by(unit_id=unit.id).count() == 1


def test_crewlink_http_endpoints(app, monkeypatch):
    _enable_crewlink(monkeypatch)
    monkeypatch.setattr(
        'core.crewlink.requests.get',
        lambda url, **kw: _Resp(200, (
            SAMPLE_EVENT_DETAIL if '/events/' in url
            else {'employer': {'slug': 'acme', 'name': 'Acme'}}
        )),
    )

    client = app.test_client()
    client.post('/auth/login', data={'username': 'admin', 'password': 'admin'}, follow_redirects=True)

    st = client.get('/api/core/integrations/crewlink/status')
    assert st.status_code == 200
    body = st.get_json()
    assert body['enabled'] is True
    assert 'clk_' not in json.dumps(body)

    h = client.get('/api/core/integrations/crewlink/health')
    assert h.status_code == 200
    assert h.get_json()['ok'] is True

    sr = client.post('/api/core/integrations/crewlink/sync/event/EVT-2026-042', json={})
    assert sr.status_code == 200
    assert sr.get_json()['roster_synced'] == 2

    roster = client.get('/api/core/integrations/crewlink/roster')
    assert roster.status_code == 200
    assert len(roster.get_json()['roster']) == 2
