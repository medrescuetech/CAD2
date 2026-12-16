"""Major-incident workspace (design section 15).

Layers a command workspace on one CAD Main incident: command roles,
structured locations, bulk unit commitment, communications/sitreps/resource
requests, casualty counts, related calls and controlled demobilisation. All
changes are chronologised on the parent incident; no data leaves the core.
"""
import json
import math
import uuid
from datetime import datetime

from extensions import db
from models import Incident, Unit
from core import chronology, service
from core.chronology import ChronologyAction as CA
from core.models import (Applications, ChronologyEntry, IncidentLink, Intake,
                         MajorIncident,
                         MajorIncidentLocation, MajorIncidentMessage,
                         MajorIncidentRole, Response)
from core.service import ConflictError, CoreError, NotFoundError

SINGLE_HOLDER_ROLES = ('INCIDENT_CONTROLLER', 'COMMUNICATIONS_COORDINATOR')
CLOSED_STATES = ('CLOSED', 'CANCELLED', 'DUPLICATE_CANCELLED')


def _chron(mi, action, actor, sess, **kwargs):
    return service._chron(action, incident_id=mi.incident_id, actor=actor,
                          session=sess, source_application=Applications.MAIN,
                          **kwargs)


def _get_mi(mi_id, sess, lock=False):
    """Load a workspace; lock=True serialises writers on the parent incident."""
    mi = sess.get(MajorIncident, mi_id)
    if mi is None:
        raise NotFoundError('Major incident')
    if lock:
        service._lock_dispatch_incident(sess, mi.incident_id)
        mi = sess.get(MajorIncident, mi_id, populate_existing=True)
    return mi


def _require_open(mi):
    if mi.status not in MajorIncident.OPEN_STATES:
        raise ConflictError('Major incident has been stood down')


def _bump(mi):
    mi.row_version = (mi.row_version or 1) + 1


def _coords(lat, lon, radius=None):
    if lat is None and lon is None:
        return None, None, None
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        raise CoreError('Latitude and longitude must be numbers')
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise CoreError('Coordinates out of range')
    if radius is not None:
        try:
            radius = float(radius)
        except (TypeError, ValueError):
            raise CoreError('radius_m must be a number')
        if radius <= 0:
            raise CoreError('radius_m must be positive')
    return lat, lon, radius


def distance_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# Activation and settings
# ---------------------------------------------------------------------------

def activate(incident_id, actor, name=None, coordination_channel=None,
             reason=None, session=None):
    sess = session or db.session
    incident = service._lock_dispatch_incident(sess, incident_id)
    if incident.lifecycle_status in CLOSED_STATES:
        raise ConflictError('Cannot declare a major incident on a closed incident')
    if incident.owning_application != Applications.MAIN:
        raise ConflictError('Escalate the incident to CAD Main before '
                            'declaring a major incident')
    mi = sess.query(MajorIncident).filter_by(incident_id=incident.id).first()
    if mi and mi.status in MajorIncident.OPEN_STATES:
        raise ConflictError('Major incident already active for this incident')
    name = (name or '').strip() or f'Major incident {incident.incident_number or incident.id}'
    if mi is None:
        mi = MajorIncident(incident_id=incident.id)
        sess.add(mi)
    else:
        _bump(mi)
    mi.name = name
    mi.status = MajorIncident.STATUS_ACTIVE
    mi.coordination_channel = coordination_channel
    mi.declared_reason = reason
    mi.activated_by_id = service._actor_id(actor)
    mi.activated_at = datetime.utcnow()
    mi.demobilisation_started_at = None
    mi.stood_down_at = None
    mi.stood_down_by_id = None
    if incident.latitude is not None and mi.area_latitude is None:
        mi.area_latitude, mi.area_longitude = incident.latitude, incident.longitude
    sess.flush()
    _chron(mi, CA.MAJOR_ACTIVATED, actor, sess,
           severity='urgent', entity_type='major_incident', entity_id=mi.id,
           summary=f'Major incident declared: {name}',
           payload={'major_incident_id': mi.id, 'name': name,
                    'coordination_channel': coordination_channel,
                    'reason': reason})
    service.emit_outbox('MajorIncidentActivated', entity_type='major_incident',
                        entity_id=mi.id, incident_id=incident.id, actor=actor,
                        session=sess)
    return mi


def update(mi_id, fields, actor, expected_version, session=None):
    sess = session or db.session
    mi = _get_mi(mi_id, sess, lock=True)
    _require_open(mi)
    if expected_version != mi.row_version:
        raise ConflictError(f'Major incident was modified (version '
                            f'{mi.row_version}); refresh and retry')
    changes = {}
    for key in ('name', 'coordination_channel', 'declared_reason'):
        if key in fields and fields[key] != getattr(mi, key):
            if key == 'name' and not (fields[key] or '').strip():
                raise CoreError('name cannot be blank')
            changes[key] = {'before': getattr(mi, key), 'after': fields[key]}
            setattr(mi, key, fields[key])
    if any(k in fields for k in ('area_latitude', 'area_longitude', 'area_radius_m')):
        lat, lon, radius = _coords(
            fields.get('area_latitude', mi.area_latitude),
            fields.get('area_longitude', mi.area_longitude),
            fields.get('area_radius_m', mi.area_radius_m))
        for key, value in (('area_latitude', lat), ('area_longitude', lon),
                           ('area_radius_m', radius)):
            if getattr(mi, key) != value:
                changes[key] = {'before': getattr(mi, key), 'after': value}
                setattr(mi, key, value)
    if not changes:
        return mi
    _bump(mi)
    _chron(mi, CA.MAJOR_UPDATED, actor, sess, entity_type='major_incident',
           entity_id=mi.id,
           summary='Major incident updated: ' + ', '.join(sorted(changes)),
           payload={'changes': changes})
    return mi


# ---------------------------------------------------------------------------
# Command roles and structured locations
# ---------------------------------------------------------------------------

def assign_role(mi_id, role, holder_name, actor, unit_id=None, user_id=None,
                agency=None, contact=None, role_label=None, session=None):
    sess = session or db.session
    mi = _get_mi(mi_id, sess, lock=True)
    _require_open(mi)
    if role not in MajorIncidentRole.ROLES:
        raise CoreError('role must be one of: ' + ', '.join(MajorIncidentRole.ROLES))
    if not (holder_name or '').strip():
        raise CoreError('holder_name is required')
    if role == 'OTHER' and not (role_label or '').strip():
        raise CoreError('role_label is required for OTHER roles')
    if unit_id is not None and sess.get(Unit, unit_id) is None:
        raise NotFoundError('Unit')
    correlation = uuid.uuid4().hex
    if role in SINGLE_HOLDER_ROLES:
        for current in sess.query(MajorIncidentRole).filter_by(
                major_incident_id=mi.id, role=role, relieved_at=None).all():
            _relieve(mi, current, actor, sess, correlation,
                     note=f'Handed over to {holder_name}')
    entry = MajorIncidentRole(
        major_incident_id=mi.id, role=role, role_label=role_label,
        holder_name=holder_name.strip(), unit_id=unit_id, user_id=user_id,
        agency=agency, contact=contact,
        assigned_by_id=service._actor_id(actor))
    sess.add(entry)
    sess.flush()
    _chron(mi, CA.MAJOR_ROLE_ASSIGNED, actor, sess, correlation_id=correlation,
           entity_type='major_incident_role', entity_id=entry.id,
           summary=f'{role_label or role}: {entry.holder_name}'
                   + (f' ({agency})' if agency else ''),
           payload=entry.to_dict())
    return entry


def _relieve(mi, entry, actor, sess, correlation=None, note=None):
    entry.relieved_at = datetime.utcnow()
    _chron(mi, CA.MAJOR_ROLE_RELIEVED, actor, sess, correlation_id=correlation,
           entity_type='major_incident_role', entity_id=entry.id,
           summary=f'{entry.role_label or entry.role}: {entry.holder_name} relieved'
                   + (f' - {note}' if note else ''),
           payload={'role_id': entry.id, 'role': entry.role, 'note': note})


def relieve_role(role_id, actor, note=None, session=None):
    sess = session or db.session
    entry = sess.get(MajorIncidentRole, role_id)
    if entry is None:
        raise NotFoundError('Role')
    mi = _get_mi(entry.major_incident_id, sess, lock=True)
    sess.refresh(entry)
    if entry.relieved_at is not None:
        raise ConflictError('Role holder already relieved')
    _relieve(mi, entry, actor, sess, note=note)
    return entry


def set_location(mi_id, kind, name, actor, latitude=None, longitude=None,
                 radius_m=None, description=None, session=None):
    sess = session or db.session
    mi = _get_mi(mi_id, sess, lock=True)
    _require_open(mi)
    if kind not in MajorIncidentLocation.KINDS:
        raise CoreError('kind must be one of: ' + ', '.join(MajorIncidentLocation.KINDS))
    if not (name or '').strip():
        raise CoreError('name is required')
    lat, lon, radius = _coords(latitude, longitude, radius_m)
    correlation = uuid.uuid4().hex
    if kind == 'INCIDENT_AREA':
        if lat is None or radius is None:
            raise CoreError('Incident area requires latitude, longitude and radius_m')
        for prior in sess.query(MajorIncidentLocation).filter_by(
                major_incident_id=mi.id, kind=kind, active=True).all():
            _close_location(mi, prior, actor, sess, correlation)
        mi.area_latitude, mi.area_longitude, mi.area_radius_m = lat, lon, radius
        _bump(mi)
    loc = MajorIncidentLocation(
        major_incident_id=mi.id, kind=kind, name=name.strip(),
        description=description, latitude=lat, longitude=lon, radius_m=radius,
        created_by_id=service._actor_id(actor))
    sess.add(loc)
    sess.flush()
    _chron(mi, CA.MAJOR_LOCATION_SET, actor, sess, correlation_id=correlation,
           entity_type='major_incident_location', entity_id=loc.id,
           summary=f'{kind.replace("_", " ").title()}: {loc.name}',
           payload=loc.to_dict())
    return loc


def _close_location(mi, loc, actor, sess, correlation=None):
    loc.active = False
    loc.closed_at = datetime.utcnow()
    if loc.kind == 'INCIDENT_AREA':
        mi.area_latitude = mi.area_longitude = mi.area_radius_m = None
        _bump(mi)
    _chron(mi, CA.MAJOR_LOCATION_CLOSED, actor, sess, correlation_id=correlation,
           entity_type='major_incident_location', entity_id=loc.id,
           summary=f'{loc.kind.replace("_", " ").title()} closed: {loc.name}',
           payload={'location_id': loc.id, 'kind': loc.kind})


def close_location(location_id, actor, session=None):
    sess = session or db.session
    loc = sess.get(MajorIncidentLocation, location_id)
    if loc is None:
        raise NotFoundError('Location')
    mi = _get_mi(loc.major_incident_id, sess, lock=True)
    sess.refresh(loc)
    if not loc.active:
        raise ConflictError('Location already closed')
    _close_location(mi, loc, actor, sess)
    return loc


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------

def _active_responses(sess, unit_id):
    return (sess.query(Response)
            .filter(Response.unit_id == unit_id,
                    Response.status.notin_(Response.TERMINAL_STATES)).all())


def _release_target(response):
    allowed = Response.PROGRESSION.get(response.status, ())
    target = next((s for s in (Response.STATUS_CLEAR, Response.STATUS_CANCELLED,
                               Response.STATUS_DEALLOCATED) if s in allowed),
                  Response.STATUS_CLEAR)
    return target, target not in allowed


def transfer_units(mi_id, unit_ids, actor, role='support', reason=None,
                   release_other=False, override_reason=None, session=None):
    """Bulk-commit units. All-or-nothing; each assignment is logged."""
    sess = session or db.session
    mi = _get_mi(mi_id, sess)
    if mi.status != MajorIncident.STATUS_ACTIVE:
        raise ConflictError('Units can only be committed while the major '
                            'incident is active')
    unit_ids = list(dict.fromkeys(int(u) for u in unit_ids or []))
    if not unit_ids:
        raise CoreError('Select at least one unit')
    # Lock all involved incidents (sources and destination) in deterministic
    # ascending ID order regardless of release_other, avoiding deadlocks
    # between concurrent release and override/non-release unit transfers.
    involved = {r.incident_id for uid in unit_ids
                for r in _active_responses(sess, uid)} | {mi.incident_id}
    for incident_id in sorted(involved):
        service._lock_dispatch_incident(sess, incident_id)
    mi = sess.get(MajorIncident, mi_id, populate_existing=True)
    if mi.status != MajorIncident.STATUS_ACTIVE:
        raise ConflictError('Units can only be committed while the major '
                            'incident is active')
    problems, plan = [], []
    for uid in unit_ids:
        unit = sess.get(Unit, uid)
        if unit is None:
            problems.append(f'Unit {uid} not found')
            continue
        if not unit.active or unit.status_key == 'out_of_service':
            problems.append(f'{unit.name} is out of service')
            continue
        active = _active_responses(sess, uid)
        if any(r.incident_id == mi.incident_id for r in active):
            problems.append(f'{unit.name} is already on this incident')
            continue
        elsewhere = [r for r in active if r.incident_id != mi.incident_id]
        if elsewhere and not release_other:
            committed = service.committed_major_incidents(
                uid, mi.incident_id, session=sess)
            if not committed:
                problems.append(f'{unit.name} is active on incident(s) '
                                + ', '.join(f'#{r.incident_id}' for r in elsewhere)
                                + '; select release from other incidents')
                continue
        plan.append((unit, elsewhere))
    if problems:
        raise ConflictError('; '.join(problems))
    if release_other and any(e for _, e in plan) and not reason:
        raise CoreError('A reason is required to release units from other incidents')
    incident = sess.get(Incident, mi.incident_id)
    for unit, _ in plan:
        service._check_major_commitment(incident, unit, actor, override_reason,
                                        sess)
    correlation = uuid.uuid4().hex
    responses = []
    for unit, elsewhere in plan:
        if release_other:
            for resp in elsewhere:
                target, retro = _release_target(resp)
                service.update_response_status(
                    resp.id, target, actor,
                    reason=f'Reassigned to major incident #{mi.incident_id}: {reason}',
                    retrospective=retro, session=sess)
        responses.append(service.assign_unit(
            mi.incident_id, unit.id, actor, role=role, session=sess,
            commitment_checked=True))
    _chron(mi, CA.MAJOR_UNITS_TRANSFERRED, actor, sess, correlation_id=correlation,
           entity_type='major_incident', entity_id=mi.id,
           summary=f'{len(responses)} unit(s) committed: '
                   + ', '.join(u.name for u, _ in plan),
           payload={'unit_ids': [u.id for u, _ in plan], 'role': role,
                    'released_from_other': release_other, 'reason': reason})
    return responses


# ---------------------------------------------------------------------------
# Communications, situation reports, resource requests
# ---------------------------------------------------------------------------

def log_message(mi_id, kind, source, text, actor, source_ref=None,
                direction='IN', resource_type=None, quantity=None, session=None):
    sess = session or db.session
    mi = _get_mi(mi_id, sess, lock=True)
    _require_open(mi)
    if kind not in MajorIncidentMessage.KINDS:
        raise CoreError('kind must be one of: ' + ', '.join(MajorIncidentMessage.KINDS))
    if source not in MajorIncidentMessage.SOURCES:
        raise CoreError('source must be one of: ' + ', '.join(MajorIncidentMessage.SOURCES))
    if direction not in ('IN', 'OUT'):
        raise CoreError('direction must be IN or OUT')
    if not (text or '').strip():
        raise CoreError('text is required')
    if kind == MajorIncidentMessage.KIND_RESOURCE_REQUEST:
        if not (resource_type or '').strip():
            raise CoreError('resource_type is required for resource requests')
        try:
            quantity = int(quantity) if quantity is not None else 1
        except (TypeError, ValueError):
            raise CoreError('quantity must be a whole number')
        if quantity < 1:
            raise CoreError('quantity must be at least 1')
    msg = MajorIncidentMessage(
        major_incident_id=mi.id, kind=kind, source=source, source_ref=source_ref,
        direction=direction, text=text.strip(), resource_type=resource_type,
        quantity=quantity if kind == MajorIncidentMessage.KIND_RESOURCE_REQUEST else None,
        request_status='OPEN' if kind == MajorIncidentMessage.KIND_RESOURCE_REQUEST else None,
        created_by_id=service._actor_id(actor))
    sess.add(msg)
    sess.flush()
    prefix = f'[{source}{"/" + source_ref if source_ref else ""} {direction}]'
    action = {MajorIncidentMessage.KIND_COMMUNICATION: CA.MAJOR_COMMUNICATION,
              MajorIncidentMessage.KIND_SITREP: CA.SITUATION_REPORT_ADDED,
              MajorIncidentMessage.KIND_RESOURCE_REQUEST: CA.RESOURCE_REQUESTED}[kind]
    summary = f'{prefix} {msg.text}'
    if kind == MajorIncidentMessage.KIND_RESOURCE_REQUEST:
        summary = f'{prefix} Request {quantity} x {resource_type}: {msg.text}'
    elif kind == MajorIncidentMessage.KIND_SITREP:
        summary = f'{prefix} SITREP: {msg.text}'
    _chron(mi, action, actor, sess, entity_type='major_incident_message',
           entity_id=msg.id, summary=summary,
           severity='attention' if kind != MajorIncidentMessage.KIND_COMMUNICATION
           else 'routine',
           payload=msg.to_dict())
    return msg


def update_resource_request(message_id, status, actor, note=None, session=None):
    sess = session or db.session
    msg = sess.get(MajorIncidentMessage, message_id)
    if msg is None or msg.kind != MajorIncidentMessage.KIND_RESOURCE_REQUEST:
        raise NotFoundError('Resource request')
    if status not in MajorIncidentMessage.REQUEST_STATES or status == 'OPEN':
        raise CoreError('status must be ACKNOWLEDGED, FULFILLED or CANCELLED')
    mi = _get_mi(msg.major_incident_id, sess, lock=True)
    sess.refresh(msg)
    if msg.request_status in ('FULFILLED', 'CANCELLED'):
        raise ConflictError(f'Request already {msg.request_status.lower()}')
    before = msg.request_status
    msg.request_status = status
    msg.resolution_note = note
    if status in ('FULFILLED', 'CANCELLED'):
        msg.resolved_at = datetime.utcnow()
    _chron(mi, CA.RESOURCE_REQUEST_UPDATED, actor, sess,
           entity_type='major_incident_message', entity_id=msg.id,
           summary=f'Request {msg.quantity} x {msg.resource_type}: '
                   f'{before} -> {status}' + (f' ({note})' if note else ''),
           payload={'before': before, 'after': status, 'note': note})
    return msg


def update_casualties(mi_id, counts, actor, mode='set', note=None,
                      source=None, session=None):
    """Set or add casualty counts by triage category."""
    sess = session or db.session
    mi = _get_mi(mi_id, sess, lock=True)
    _require_open(mi)
    if mode not in ('set', 'add'):
        raise CoreError('mode must be set or add')
    if not counts:
        raise CoreError('counts are required')
    before = mi.casualties()
    after = dict(before)
    for category, value in counts.items():
        if category not in MajorIncident.CASUALTY_CATEGORIES:
            raise CoreError('category must be one of: '
                            + ', '.join(MajorIncident.CASUALTY_CATEGORIES))
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise CoreError(f'{category} must be a whole number')
        new = after.get(category, 0) + value if mode == 'add' else value
        if new < 0:
            raise CoreError(f'{category} cannot be negative')
        after[category] = new
    if after == before:
        return mi
    mi.casualties_json = json.dumps(after, sort_keys=True)
    _bump(mi)
    total = sum(v for k, v in after.items() if k != 'uninjured')
    _chron(mi, CA.CASUALTY_COUNT_UPDATED, actor, sess, severity='attention',
           entity_type='major_incident', entity_id=mi.id,
           summary=f'Casualty count {total}: '
                   + ', '.join(f'{k} {v}' for k, v in sorted(after.items()))
                   + (f' ({note})' if note else ''),
           payload={'before': before, 'after': after, 'mode': mode,
                    'note': note, 'source': source})
    return mi


# ---------------------------------------------------------------------------
# Related calls
# ---------------------------------------------------------------------------

def pending_related_calls(mi_id, include_intakes=True, session=None):
    """Open incidents/intakes linked to, or located inside, the incident area.

    Intakes are Call Taker records; callers without intake access pass
    include_intakes=False.
    """
    sess = session or db.session
    mi = _get_mi(mi_id, sess)
    linked = set()
    for link in sess.query(IncidentLink).filter(
            (IncidentLink.incident_id == mi.incident_id) |
            (IncidentLink.related_incident_id == mi.incident_id)).all():
        linked.add(link.related_incident_id if link.incident_id == mi.incident_id
                   else link.incident_id)
    has_area = mi.area_latitude is not None and mi.area_radius_m
    results = []
    incidents = (sess.query(Incident)
                 .filter(Incident.id != mi.incident_id,
                         Incident.lifecycle_status.notin_(CLOSED_STATES)).all())
    for inc in incidents:
        dist = None
        if has_area and inc.latitude is not None and inc.longitude is not None:
            dist = distance_m(mi.area_latitude, mi.area_longitude,
                              inc.latitude, inc.longitude)
        in_area = dist is not None and dist <= mi.area_radius_m
        if in_area or inc.id in linked:
            results.append({
                'type': 'incident', 'id': inc.id,
                'incident_number': inc.incident_number,
                'location': inc.location, 'priority': inc.priority,
                'lifecycle_status': inc.lifecycle_status,
                'linked': inc.id in linked, 'in_area': in_area,
                'distance_m': round(dist) if dist is not None else None,
                'created_at': inc.created_at.isoformat() if inc.created_at else None,
            })
    if has_area and include_intakes:
        for intake in sess.query(Intake).filter(
                Intake.state == Intake.STATE_OPEN,
                Intake.latitude.isnot(None),
                Intake.longitude.isnot(None)).all():
            dist = distance_m(mi.area_latitude, mi.area_longitude,
                              intake.latitude, intake.longitude)
            if dist <= mi.area_radius_m:
                results.append({
                    'type': 'intake', 'id': intake.id,
                    'location': intake.location_text,
                    'priority': intake.priority_code,
                    'lifecycle_status': intake.state, 'linked': False,
                    'in_area': True, 'distance_m': round(dist),
                    'created_at': intake.created_at.isoformat()
                    if intake.created_at else None,
                })
    results.sort(key=lambda r: (r['distance_m'] is None, r['distance_m'] or 0))
    return results


# ---------------------------------------------------------------------------
# Demobilisation
# ---------------------------------------------------------------------------

def start_demobilisation(mi_id, actor, reason=None, session=None):
    sess = session or db.session
    mi = _get_mi(mi_id, sess, lock=True)
    if mi.status != MajorIncident.STATUS_ACTIVE:
        raise ConflictError(f'Major incident is {mi.status}')
    mi.status = MajorIncident.STATUS_DEMOBILISING
    mi.demobilisation_started_at = datetime.utcnow()
    _bump(mi)
    _chron(mi, CA.MAJOR_DEMOBILISATION_STARTED, actor, sess, severity='attention',
           entity_type='major_incident', entity_id=mi.id,
           summary='Demobilisation started' + (f': {reason}' if reason else ''),
           payload={'reason': reason})
    return mi


def demobilise_units(mi_id, unit_ids, actor, reason=None, session=None):
    """Release units in the given order and verify each returns to the pool."""
    sess = session or db.session
    mi = _get_mi(mi_id, sess, lock=True)
    if mi.status != MajorIncident.STATUS_DEMOBILISING:
        raise ConflictError('Start demobilisation before releasing units')
    unit_ids = list(dict.fromkeys(int(u) for u in unit_ids or []))
    if not unit_ids:
        raise CoreError('Select at least one unit')
    plan = []
    for uid in unit_ids:
        resps = [r for r in _active_responses(sess, uid)
                 if r.incident_id == mi.incident_id]
        if not resps:
            unit = sess.get(Unit, uid)
            raise ConflictError(f'{unit.name if unit else uid} has no active '
                                'response on this incident')
        plan.append((uid, resps))
    already = (sess.query(db.func.count()).select_from(ChronologyEntry)
               .filter_by(incident_id=mi.incident_id,
                          action_type=CA.MAJOR_UNIT_DEMOBILISED).scalar() or 0)
    results = []
    for seq, (uid, resps) in enumerate(plan, start=already + 1):
        for resp in resps:
            target, retro = _release_target(resp)
            service.update_response_status(
                resp.id, target, actor,
                reason=reason or 'Major incident demobilisation',
                retrospective=retro, session=sess)
        unit = sess.get(Unit, uid)
        sess.flush()
        other = [r.incident_id for r in _active_responses(sess, uid)]
        verified = unit.status_key == 'available'
        result = {'unit_id': uid, 'unit_name': unit.name, 'sequence': seq,
                  'status': unit.status, 'available': verified,
                  'other_active_incidents': other}
        _chron(mi, CA.MAJOR_UNIT_DEMOBILISED, actor, sess,
               severity='routine' if verified else 'warning',
               entity_type='unit', entity_id=uid,
               summary=f'Demob #{seq}: {unit.name} released; '
                       + ('available' if verified else
                          f'NOT available (status {unit.status})'),
               payload=result)
        results.append(result)
    return results


def stand_down(mi_id, actor, note=None, session=None):
    sess = session or db.session
    mi = _get_mi(mi_id, sess, lock=True)
    if mi.status != MajorIncident.STATUS_DEMOBILISING:
        raise ConflictError('Start demobilisation before standing down')
    remaining = (sess.query(Response).filter_by(incident_id=mi.incident_id)
                 .filter(Response.status.notin_(Response.TERMINAL_STATES)).count())
    if remaining:
        raise ConflictError(f'{remaining} unit(s) still committed; demobilise '
                            'them first')
    open_requests = (sess.query(MajorIncidentMessage)
                     .filter_by(major_incident_id=mi.id,
                                kind=MajorIncidentMessage.KIND_RESOURCE_REQUEST)
                     .filter(MajorIncidentMessage.request_status.in_(
                         ('OPEN', 'ACKNOWLEDGED'))).count())
    if open_requests:
        raise ConflictError(f'{open_requests} resource request(s) still open')
    correlation = uuid.uuid4().hex
    for role in sess.query(MajorIncidentRole).filter_by(
            major_incident_id=mi.id, relieved_at=None).all():
        _relieve(mi, role, actor, sess, correlation, note='Stood down')
    for loc in sess.query(MajorIncidentLocation).filter_by(
            major_incident_id=mi.id, active=True).all():
        _close_location(mi, loc, actor, sess, correlation)
    mi.status = MajorIncident.STATUS_STOOD_DOWN
    mi.stood_down_at = datetime.utcnow()
    mi.stood_down_by_id = service._actor_id(actor)
    _bump(mi)
    _chron(mi, CA.MAJOR_STOOD_DOWN, actor, sess, severity='attention',
           correlation_id=correlation, entity_type='major_incident',
           entity_id=mi.id,
           summary='Major incident stood down' + (f': {note}' if note else ''),
           payload={'note': note, 'casualties': mi.casualties()})
    service.emit_outbox('MajorIncidentStoodDown', entity_type='major_incident',
                        entity_id=mi.id, incident_id=mi.incident_id, actor=actor,
                        session=sess)
    return mi


# ---------------------------------------------------------------------------
# Read models
# ---------------------------------------------------------------------------

def workspace(mi_id, include_intakes=True, session=None):
    sess = session or db.session
    mi = _get_mi(mi_id, sess)
    incident = sess.get(Incident, mi.incident_id)
    responses = []
    for r in (sess.query(Response).filter_by(incident_id=mi.incident_id)
              .order_by(Response.sequence_no).all()):
        d = r.to_dict()
        unit = sess.get(Unit, r.unit_id) if r.unit_id else None
        d['unit_name'] = unit.name if unit else None
        d['unit_status'] = unit.status if unit else None
        d['active'] = r.status not in Response.TERMINAL_STATES
        responses.append(d)
    return {
        'major_incident': mi.to_dict(),
        'incident': {
            'id': incident.id, 'incident_number': incident.incident_number,
            'location': incident.location, 'priority': incident.priority,
            'lifecycle_status': incident.lifecycle_status,
            'latitude': incident.latitude, 'longitude': incident.longitude,
            'description': incident.description,
            'row_version': incident.row_version,
        },
        'roles': [r.to_dict() for r in sess.query(MajorIncidentRole)
                  .filter_by(major_incident_id=mi.id)
                  .order_by(MajorIncidentRole.assigned_at).all()],
        'locations': [l.to_dict() for l in sess.query(MajorIncidentLocation)
                      .filter_by(major_incident_id=mi.id)
                      .order_by(MajorIncidentLocation.created_at).all()],
        'messages': [m.to_dict() for m in sess.query(MajorIncidentMessage)
                     .filter_by(major_incident_id=mi.id)
                     .order_by(MajorIncidentMessage.created_at.desc(),
                               MajorIncidentMessage.id.desc()).all()],
        'responses': responses,
        'committed_units': sum(1 for r in responses if r['active']),
        'related_calls': pending_related_calls(
            mi.id, include_intakes=include_intakes, session=sess),
    }


def export(mi_id, include_intakes=True, session=None):
    sess = session or db.session
    data = workspace(mi_id, include_intakes=include_intakes, session=sess)
    data['chronology'] = [e.to_dict() for e in chronology.history(
        data['major_incident']['incident_id'], newest_first=False, session=sess)]
    data['exported_at'] = datetime.utcnow().isoformat()
    return data


def candidate_units(mi_id, session=None):
    """In-service units with their current commitments, for bulk transfer."""
    sess = session or db.session
    mi = _get_mi(mi_id, sess)
    rows = []
    for unit in sess.query(Unit).filter(Unit.active.is_(True)).order_by(Unit.name):
        active = _active_responses(sess, unit.id)
        committed = service.committed_major_incidents(
            unit.id, mi.incident_id, session=sess)
        rows.append({
            'id': unit.id, 'name': unit.name, 'status': unit.status,
            'available': unit.is_available,
            'out_of_service': unit.status_key == 'out_of_service',
            'on_this_incident': any(r.incident_id == mi.incident_id for r in active),
            'active_incidents': sorted({r.incident_id for r in active
                                        if r.incident_id != mi.incident_id}),
            'committed_to': [m.incident_id for m in committed],
        })
    return rows
