"""CrewLink read-only API connector.

Pulls events, teams/positions, and rostered crew with qualifications from
CrewLink's Platform API (`/api/v1/employers/{employer}/...`) into CAD2
`EventWorkspace`, `Unit`, and `CrewLinkRosterEntry` records. Configuration is
environment-driven and inert until CREWLINK_ENABLED=1.
"""
import json
import logging
import os
from datetime import date, datetime

import requests

from extensions import db
from core.models import CrewLinkRosterEntry, EventWorkspace
from models import Unit

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 15

# CrewLink event status -> CAD2 EventWorkspace status
EVENT_STATUS_MAP = {
    'draft': EventWorkspace.STATUS_DRAFT,
    'potential': EventWorkspace.STATUS_DRAFT,
    'quoted': EventWorkspace.STATUS_DRAFT,
    'confirmed': EventWorkspace.STATUS_ACTIVE,
    'rescheduled': EventWorkspace.STATUS_ACTIVE,
    'completed': EventWorkspace.STATUS_CLOSED,
    'cancelled': EventWorkspace.STATUS_CLOSED,
}

# Map CrewLink scope names -> PCR skill_set enum values (PCR spec section 5.3)
PCR_SKILL_SET_ALIASES = (
    ('intensive care', 'Intensive care paramedic'),
    ('icp', 'Intensive care paramedic'),
    ('mica', 'MICA paramedic'),
    ('advanced life support', 'Advanced life support paramedic'),
    ('als', 'Advanced life support paramedic'),
    ('paramedic', 'Paramedic'),
    ('doctor', 'Doctor'),
    ('medical officer', 'Doctor'),
    ('nurse', 'Nurse'),
    ('rn', 'Nurse'),
    ('first aid', 'Event first aider'),
    ('medic', 'Event first aider'),
    ('student', 'Student'),
)


def config():
    return {
        'enabled': os.environ.get('CREWLINK_ENABLED') == '1',
        'base_url': os.environ.get('CREWLINK_BASE_URL', '').rstrip('/'),
        'employer': os.environ.get('CREWLINK_EMPLOYER', '').strip(),
        'api_token': os.environ.get('CREWLINK_API_TOKEN', '').strip(),
        'timeout': int(os.environ.get('CREWLINK_TIMEOUT_S', str(DEFAULT_TIMEOUT_S))),
    }


def _require_configured(cfg):
    if not cfg['base_url'] or not cfg['employer'] or not cfg['api_token']:
        raise RuntimeError(
            'CREWLINK_BASE_URL, CREWLINK_EMPLOYER, and CREWLINK_API_TOKEN must be set'
        )


def _get(path, params=None):
    cfg = config()
    _require_configured(cfg)
    url = f"{cfg['base_url']}/api/v1/employers/{cfg['employer']}{path}"
    resp = requests.get(
        url,
        params={k: v for k, v in (params or {}).items() if v is not None and v != ''},
        headers={
            'Authorization': f"Bearer {cfg['api_token']}",
            'Accept': 'application/json',
        },
        timeout=cfg['timeout'],
    )
    resp.raise_for_status()
    return resp.json() if resp.content else {}


def status_summary(session=None):
    cfg = config()
    sess = session or db.session
    return {
        'enabled': cfg['enabled'],
        'configured': bool(cfg['base_url'] and cfg['employer'] and cfg['api_token']),
        'base_url': cfg['base_url'],
        'employer': cfg['employer'],
        'synced_roster_entries': sess.query(CrewLinkRosterEntry).count(),
    }


def check_health():
    cfg = config()
    if not (cfg['base_url'] and cfg['employer'] and cfg['api_token']):
        return {
            'ok': False,
            'error': 'CREWLINK_BASE_URL, CREWLINK_EMPLOYER, and CREWLINK_API_TOKEN must be set',
        }
    data = _get('')
    employer = data.get('employer') or {}
    return {
        'ok': bool(employer.get('slug')),
        'employer': employer,
    }


def fetch_events(status=None, from_date=None, to_date=None, limit=100):
    return _get('/events', {
        'status': status,
        'from': from_date,
        'to': to_date,
        'limit': limit,
    }).get('events', [])


def fetch_event_detail(event_key):
    return _get(f'/events/{event_key}')


def fetch_crew(active=True):
    return _get('/crew', {'active': '1' if active else '0'}).get('crew', [])


def fetch_roster(event_id=None, from_date=None, to_date=None, status=None):
    return _get('/roster', {
        'event_id': event_id,
        'from': from_date,
        'to': to_date,
        'status': status,
    }).get('assignments', [])


def _parse_iso_date(val):
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def _upsert_workspace(ev, sess):
    code = (ev.get('ref_no') or f"CL-{ev.get('id')}")[:32]
    ws = sess.query(EventWorkspace).filter_by(code=code).first()
    created = ws is None
    if ws is None:
        ws = EventWorkspace(code=code, name=(ev.get('name') or code)[:200])
        sess.add(ws)
    ws.name = (ev.get('name') or ws.name)[:200]
    venue = ev.get('venue') or {}
    venue_name = venue.get('name') or ev.get('location_address')
    if venue_name:
        ws.venue_name = str(venue_name)[:200]
    ws.start_date = _parse_iso_date(ev.get('starts_at')) or ws.start_date
    ws.end_date = _parse_iso_date(ev.get('ends_at')) or ws.end_date
    if ev.get('timezone'):
        ws.timezone = str(ev['timezone'])[:64]
    ws.status = EVENT_STATUS_MAP.get(ev.get('status'), ws.status or EventWorkspace.STATUS_DRAFT)
    if ev.get('site_first_aid_room'):
        ws.command_location = str(ev['site_first_aid_room'])[:200]
    if ev.get('client_name'):
        ws.responsible_agency = str(ev['client_name'])[:200]
    sess.flush()
    return ws, created


def sync_events(status=None, from_date=None, to_date=None, session=None):
    """Pull CrewLink events into CAD2 EventWorkspace rows."""
    cfg = config()
    if not cfg['enabled']:
        return {'enabled': False, 'created': 0, 'updated': 0, 'workspaces': []}
    events = fetch_events(status=status, from_date=from_date, to_date=to_date)
    sess = session or db.session
    created = updated = 0
    workspaces = []
    for ev in events:
        ws, is_new = _upsert_workspace(ev, sess)
        if is_new:
            created += 1
        else:
            updated += 1
        workspaces.append(ws.to_dict())
    sess.commit()
    return {
        'enabled': True,
        'created': created,
        'updated': updated,
        'workspaces': workspaces,
    }


def sync_event_roster(event_key, create_units=True, session=None):
    """Sync one CrewLink event: EventWorkspace, team Units, and rostered crew."""
    cfg = config()
    if not cfg['enabled']:
        return {'enabled': False, 'units_created': 0, 'roster_synced': 0, 'roster_removed': 0}

    detail = fetch_event_detail(event_key)
    ev = detail.get('event') or {}
    teams = detail.get('teams') or []
    sess = session or db.session

    ws, ws_created = _upsert_workspace(ev, sess)
    external_event_id = int(ev['id'])
    event_ref = ev.get('ref_no') or ws.code

    units_created = 0
    roster_synced = 0
    seen_assignment_ids = set()
    now = datetime.utcnow()

    for team in teams:
        team_name = (team.get('name') or '').strip()
        unit = None
        if team_name:
            unit_name = team_name[:64]
            unit = sess.query(Unit).filter_by(name=unit_name).first()
            if unit is None and create_units:
                unit = Unit(
                    name=unit_name,
                    active=True,
                    status='available',
                    location=(ws.venue_name or '')[:200] or None,
                )
                sess.add(unit)
                sess.flush()
                units_created += 1

        for pos in team.get('positions') or []:
            pos_type = (pos.get('position_type') or '').strip()
            for assign in pos.get('assignments') or []:
                ext_id = int(assign['id'])
                seen_assignment_ids.add(ext_id)
                person = assign.get('person') or {}
                scope = person.get('scope') or {}

                row = sess.query(CrewLinkRosterEntry).filter_by(
                    external_assignment_id=ext_id).first()
                if row is None:
                    row = CrewLinkRosterEntry(
                        external_assignment_id=ext_id,
                        external_event_id=external_event_id,
                        person_name=(person.get('name') or 'Unknown')[:200],
                    )
                    sess.add(row)

                row.external_event_id = external_event_id
                row.event_ref = event_ref[:64]
                row.event_workspace_id = ws.id
                row.team_name = team_name[:128] or None
                row.unit_id = unit.id if unit else None
                row.position_type = pos_type[:128] or None
                row.status = (assign.get('status') or '')[:32] or None
                row.starts_at = assign.get('starts_at')
                row.ends_at = assign.get('ends_at')
                row.person_external_id = person.get('id')
                row.person_name = (person.get('name') or 'Unknown')[:200]
                row.person_email = (person.get('email') or '')[:200] or None
                row.member_no = (person.get('member_no') or '')[:64] or None
                row.phone = (person.get('phone') or '')[:64] or None
                row.scope_name = (scope.get('name') or '')[:128] or None
                row.scope_rank = int(scope.get('rank') or 0)
                row.qualifications_json = json.dumps(person.get('qualifications') or [])
                row.endorsements_json = json.dumps(person.get('endorsements') or [])
                row.synced_at = now
                roster_synced += 1

    stale_q = sess.query(CrewLinkRosterEntry).filter_by(
        external_event_id=external_event_id)
    if seen_assignment_ids:
        stale_q = stale_q.filter(
            ~CrewLinkRosterEntry.external_assignment_id.in_(seen_assignment_ids))
    roster_removed = stale_q.delete(synchronize_session=False)

    sess.commit()
    return {
        'enabled': True,
        'workspace': ws.to_dict(),
        'workspace_created': ws_created,
        'units_created': units_created,
        'roster_synced': roster_synced,
        'roster_removed': roster_removed,
    }


def _map_pcr_skill_set(scope_name):
    if not scope_name:
        return None
    low = scope_name.lower()
    for needle, pcr_label in PCR_SKILL_SET_ALIASES:
        if needle in low:
            return pcr_label
    return 'Other'


def _map_pcr_role(position_type):
    low = (position_type or '').lower()
    if 'driver' in low:
        return 'Driver'
    if 'student' in low:
        return 'Student'
    if 'observer' in low:
        return 'Observer'
    return 'Attendant'


def pcr_crew_for_unit(unit_id, event_workspace_id=None, session=None):
    """Return (crew_list, highest_skill_set) for PCR units[] payload."""
    if not unit_id:
        return [], None
    sess = session or db.session
    q = sess.query(CrewLinkRosterEntry).filter(
        CrewLinkRosterEntry.unit_id == unit_id,
        CrewLinkRosterEntry.status.notin_(('declined', 'cancelled')),
    )
    if event_workspace_id:
        ws_rows = q.filter(
            CrewLinkRosterEntry.event_workspace_id == event_workspace_id
        ).order_by(CrewLinkRosterEntry.scope_rank.desc(), CrewLinkRosterEntry.id).all()
        rows = ws_rows if ws_rows else q.order_by(
            CrewLinkRosterEntry.scope_rank.desc(), CrewLinkRosterEntry.id).all()
    else:
        rows = q.order_by(
            CrewLinkRosterEntry.scope_rank.desc(), CrewLinkRosterEntry.id).all()

    if not rows:
        return [], None

    crew = []
    seen_people = set()
    highest_skill = None
    for r in rows:
        key = r.person_external_id or r.person_name
        if key in seen_people:
            continue
        seen_people.add(key)
        entry = {
            'role': _map_pcr_role(r.position_type),
            'name': r.person_name,
        }
        if r.member_no:
            entry['employee_number'] = r.member_no
        crew.append(entry)
        if highest_skill is None and r.scope_name:
            highest_skill = _map_pcr_skill_set(r.scope_name)
    return crew, highest_skill
