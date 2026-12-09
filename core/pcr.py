"""PCR integration sender (spec: PCR CAD integration API v0.1).

Pushes CAD jobs to https://pcr.akgmed.org/{client}/cad/v1 via the durable
outbox: every domain change enqueues a PENDING OutboxEvent inside the same
transaction, and `deliver_pending()` sends them in order, per job, with the
monotonic `seq`, Idempotency-Key and optional HMAC request signing the spec
requires. Configuration is entirely environment-driven so the connector is
inert until PCR_ENABLED=1.
"""
import hashlib
import hmac
import json
import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Lock

import requests
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import aliased

from extensions import db
from core.models import Intake, OutboxEvent, PcrJob, Response
from models import Incident, Unit

logger = logging.getLogger(__name__)
_delivery_lock = Lock()

PCR_EVENT_PREFIX = 'pcr.'
EVT_JOB_UPDATE = PCR_EVENT_PREFIX + 'job_update'
EVT_STATUS = PCR_EVENT_PREFIX + 'status_event'
EVT_UNIT = PCR_EVENT_PREFIX + 'unit_update'
EVT_CANCEL = PCR_EVENT_PREFIX + 'cancel'

# Response.status -> PCR event type (spec 4.3)
STATUS_EVENT_TYPES = {
    Response.STATUS_DISPATCHED: 'dispatched',
    Response.STATUS_EN_ROUTE: 'mobile',
    Response.STATUS_ARRIVED_SCENE: 'at_scene',
    Response.STATUS_DEPARTED_SCENE: 'depart_scene',
    Response.STATUS_ARRIVED_DESTINATION: 'at_destination',
    Response.STATUS_CLEAR: 'clear',
    'STOOD_DOWN': 'stood_down',
}

# Incident.priority: 4=critical .. 1=low
PRIORITY_LABELS = {4: 'Priority 1', 3: 'Priority 2', 2: 'Priority 3',
                   1: 'Non-urgent'}

RETRYABLE_HTTP = {408, 429, 500, 502, 503}
BACKOFF_CAP_S = 300
JOB_TIMEOUT_S = 15


def config():
    return {
        'enabled': os.environ.get('PCR_ENABLED') == '1',
        'base_url': os.environ.get('PCR_BASE_URL',
                                   'https://pcr.akgmed.org').rstrip('/'),
        'client': os.environ.get('PCR_CLIENT', ''),
        'api_key': os.environ.get('PCR_API_KEY', ''),
        'require_signing': os.environ.get('PCR_REQUIRE_SIGNING') == '1',
        'timeout': int(os.environ.get('PCR_TIMEOUT_S', str(JOB_TIMEOUT_S))),
        'poll_seconds': int(os.environ.get('PCR_POLL_S', '5')),
    }


def _base(cfg):
    return f"{cfg['base_url']}/{cfg['client']}/cad/v1"


def _iso(dt):
    """ISO 8601 with offset, UTC (spec: never send naive local time)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


# ---------------------------------------------------------------- payload map

def _allocate_job_sequence(incident, session):
    """Create or advance a job under the same transaction as its outbox row."""
    insert = (sqlite_insert if session.get_bind().dialect.name == 'sqlite'
              else postgresql_insert)
    statement = insert(PcrJob).values(
        incident_id=incident.id, cad_job_id=incident.incident_uuid,
        seq=1, status='PENDING')
    session.execute(statement.on_conflict_do_update(
        index_elements=[PcrJob.incident_id],
        set_={'seq': PcrJob.seq + 1, 'status': 'PENDING',
              'updated_at': datetime.utcnow()},
    ))
    return session.query(PcrJob.seq, PcrJob.cad_job_id).filter_by(
        incident_id=incident.id).one()


def _intake_for(incident, session=None):
    sess = session or db.session
    return sess.query(Intake).filter_by(incident_id=incident.id)\
        .order_by(Intake.created_at).first()


def _units_payload(incident, session):
    units = []
    for resp in session.query(Response).filter_by(incident_id=incident.id)\
            .filter(Response.status != Response.STATUS_CLEAR).all():
        unit = session.get(Unit, resp.unit_id) if resp.unit_id else None
        entry = {
            'callsign': (unit.name if unit else None) or
                        f'unit-{resp.unit_id}',
            'vehicle': unit.name if unit else None,
        }
        skill = getattr(unit, 'skill_set', None) if unit else None
        if skill:
            entry['skill_set'] = skill
        units.append({k: v for k, v in entry.items() if v is not None})
    return units[:10]


def job_payload(incident, seq, session=None):
    """PUT /jobs/{cad_job_id} body per spec section 5.1."""
    intake = _intake_for(incident, session)
    body = {
        'seq': seq,
        'incident_number': incident.incident_number or str(incident.id),
        'created_at': _iso(incident.created_at),
        'priority': PRIORITY_LABELS.get(
            getattr(incident, 'priority', None), 'Priority 3'),
        'case_given_as': (intake.problem_text if intake else None) or
                         incident.description or '',
        'event_name': incident.event_workspace.name
                      if getattr(incident, 'event_workspace', None) else None,
        'location': {
            'type': 'Event site' if incident.event_workspace_id
                    else 'Public place',
            'address': (intake.location_text if intake else None) or
                       incident.location,
            'lat': incident.latitude,
            'lon': incident.longitude,
            'access_notes': intake.operator_summary
                            if intake and intake.operator_summary else None,
        },
        'times': {
            'call_received': _iso(intake.created_at if intake
                                  else incident.created_at),
        },
        'units': _units_payload(incident, session or db.session),
    }
    if incident.event_workspace_id:
        body['special_event'] = 'Public event or mass gathering'
    if intake and getattr(intake, 'caller_name', None) and \
            os.environ.get('PCR_STORE_CALLER') == '1':
        body['caller'] = {'name': intake.caller_name,
                          'phone': intake.callback_number}
    body['location'] = {k: v for k, v in body['location'].items()
                        if v is not None}
    body['times'] = {k: v for k, v in body['times'].items() if v}
    return {k: v for k, v in body.items() if v is not None}


# --------------------------------------------------------------- enqueue API

def _enqueue(incident, event_type, payload, session=None,
             idempotency_key=None):
    sess = session or db.session
    event = OutboxEvent(
        event_type=event_type,
        occurred_at=datetime.utcnow(),
        source_application=incident.owning_application or 'MAIN',
        correlation_id=incident.incident_uuid,
        entity_type='incident',
        entity_id=str(incident.id),
        incident_id=incident.id,
        payload_json=json.dumps(payload, default=str),
        idempotency_key=idempotency_key,
    )
    sess.add(event)
    return event


def enqueue_job_update(incident, session=None):
    """Full-job PUT: bumps seq and queues the current snapshot."""
    if not config()['enabled']:
        return None
    sess = session or db.session
    seq, job_id = _allocate_job_sequence(incident, sess)
    payload = job_payload(incident, seq, sess)
    return _enqueue(incident, EVT_JOB_UPDATE, payload, session,
                    idempotency_key=f'pcr-job-{job_id}-{seq}')


def enqueue_status_event(incident, status, at, unit_callsign=None,
                         destination=None, session=None):
    if not config()['enabled']:
        return None
    pcr_type = STATUS_EVENT_TYPES.get(status)
    if pcr_type is None:
        return None
    event_id = f'{incident.incident_uuid}-{status}'
    seq, _ = _allocate_job_sequence(incident, session or db.session)
    payload = {'event_id': event_id, 'type': pcr_type, 'at': _iso(at),
               'seq': seq}
    if unit_callsign:
        payload['unit'] = unit_callsign
    if destination:
        payload['destination'] = destination
    key = hashlib.sha256(f'pcr-evt-{event_id}-{seq}'.encode()).hexdigest()
    return _enqueue(incident, EVT_STATUS, payload, session, idempotency_key=key)


def enqueue_cancel(incident, reason, at, session=None):
    if not config()['enabled']:
        return None
    seq, job_id = _allocate_job_sequence(incident, session or db.session)
    return _enqueue(incident, EVT_CANCEL,
                    {'seq': seq,
                     'reason': reason or 'Cancelled by control',
                     'at': _iso(at)},
                    session,
                    idempotency_key=f'pcr-cancel-{job_id}-{seq}')


# ----------------------------------------------------------------- delivery

def _sign(cfg, raw_body):
    ts = str(int(time.time()))
    secret = cfg['api_key'].split('_', 2)[-1]
    sig = hmac.new(secret.encode(), f'{ts}.{raw_body}'.encode(),
                   hashlib.sha256).hexdigest()
    return {'X-PCR-Timestamp': ts, 'X-PCR-Signature': f'v1={sig}'}


def _request(cfg, method, path, body, idempotency_key=None):
    raw = json.dumps(body) if body is not None else ''
    headers = {
        'Authorization': f"Bearer {cfg['api_key']}",
        'Accept': 'application/json',
    }
    if body is not None:
        headers['Content-Type'] = 'application/json'
    if idempotency_key:
        headers['Idempotency-Key'] = idempotency_key
    if cfg['require_signing']:
        headers.update(_sign(cfg, raw))
    url = _base(cfg) + path
    return requests.request(method, url, data=raw or None, headers=headers,
                            timeout=cfg['timeout'])


def _next_attempt(retry_count):
    delay = min(2 ** retry_count, BACKOFF_CAP_S)
    return datetime.utcnow() + timedelta(seconds=delay)


def _mark_failed(event, msg):
    event.retry_count += 1
    event.last_error = msg[:500]
    event.next_attempt_at = _next_attempt(event.retry_count)


@contextmanager
def _delivery_transaction(session):
    """Keep delivery selection and reconciliation mutually exclusive through commit."""
    with _delivery_lock:
        try:
            if session.get_bind().dialect.name == 'postgresql':
                session.execute(db.select(db.func.pg_advisory_xact_lock(
                    db.func.hashtext('cad2.pcr.delivery'))))
            yield
            session.commit()
        except Exception:
            session.rollback()
            raise


def _deliver_one(cfg, event):
    """Send one outbox event; returns 'ok' | 'drop' | 'retry' | 'dead'."""
    payload = event.payload()
    job = PcrJob.query.filter_by(incident_id=event.incident_id).first()
    cad_job_id = job.cad_job_id if job else payload.get('cad_job_id')
    try:
        if event.event_type == EVT_JOB_UPDATE:
            r = _request(cfg, 'PUT', f'/jobs/{cad_job_id}', payload,
                         idempotency_key=event.idempotency_key)
        elif event.event_type == EVT_STATUS:
            r = _request(cfg, 'POST', f'/jobs/{cad_job_id}/events', payload,
                         idempotency_key=event.idempotency_key)
        elif event.event_type == EVT_UNIT:
            callsign = payload.get('callsign', '')
            r = _request(cfg, 'PUT',
                         f'/jobs/{cad_job_id}/units/{callsign}', payload)
        elif event.event_type == EVT_CANCEL:
            r = _request(cfg, 'POST', f'/jobs/{cad_job_id}/cancel', payload,
                         idempotency_key=event.idempotency_key)
        else:
            return 'drop'
    except requests.RequestException as exc:
        _mark_failed(event, f'network: {exc}')
        return 'retry'

    code = r.status_code
    if code in (200, 201):
        data = r.json() if r.content else {}
        if job is not None:
            job.delivered_seq = max(job.delivered_seq,
                                    payload.get('seq') or 0)
            case = (data.get('pcr') or {}).get('case_id')
            if case:
                job.pcr_case_id = case
            job.status = 'SYNCED'
            job.last_error = None
        return 'ok'
    if code == 409 and 'stale_sequence' in r.text:
        # PCR already holds a newer seq: drop per spec
        return 'drop'
    if code in RETRYABLE_HTTP:
        _mark_failed(event, f'http {code}: {r.text[:200]}')
        return 'retry'
    _mark_failed(event, f'http {code}: {r.text[:200]}')
    return 'dead'


def deliver_pending(limit=50, session=None):
    """Deliver due PENDING pcr.* events in creation order.

    A job's earliest unpublished event blocks later events, including while
    waiting for a retry or reconciliation after failure. Other jobs keep flowing.
    """
    cfg = config()
    if not cfg['enabled']:
        return {'sent': 0, 'retried': 0, 'dropped': 0, 'dead': 0}

    sess = session or db.session
    with _delivery_transaction(sess):
        return _deliver_due(cfg, limit, sess)


def _deliver_due(cfg, limit, sess):
    now = datetime.utcnow()
    earlier = aliased(OutboxEvent)
    blocked = sess.query(earlier.id).filter(
        earlier.event_type.like(PCR_EVENT_PREFIX + '%'),
        earlier.status.in_((OutboxEvent.STATUS_PENDING, OutboxEvent.STATUS_FAILED)),
        earlier.incident_id == OutboxEvent.incident_id,
        earlier.id < OutboxEvent.id,
    ).exists()
    events = (sess.query(OutboxEvent)
              .filter(OutboxEvent.event_type.like(PCR_EVENT_PREFIX + '%'),
                      OutboxEvent.status == OutboxEvent.STATUS_PENDING,
                      ~blocked)
              .filter((OutboxEvent.next_attempt_at.is_(None)) |
                      (OutboxEvent.next_attempt_at <= now))
              .order_by(OutboxEvent.id)
              .limit(limit).all())
    sent = retried = dropped = dead = 0
    for event in events:
        outcome = _deliver_one(cfg, event)
        if outcome in ('ok', 'drop'):
            event.status = OutboxEvent.STATUS_PUBLISHED
            event.published_at = datetime.utcnow()
            sent += 1
            dropped += outcome == 'drop'
        elif outcome == 'retry':
            retried += 1
        else:
            event.status = OutboxEvent.STATUS_FAILED
            dead += 1
    return {'sent': sent, 'retried': retried, 'dropped': dropped,
            'dead': dead}


def queue_stats(session=None):
    sess = session or db.session
    pending = (OutboxEvent.query
               .filter(OutboxEvent.event_type.like(PCR_EVENT_PREFIX + '%'),
                       OutboxEvent.status == OutboxEvent.STATUS_PENDING)
               .order_by(OutboxEvent.created_at).all())
    oldest = pending[0].created_at if pending else None
    return {
        'enabled': config()['enabled'],
        'depth': len(pending),
        'oldest_pending_age_s': int(
            (datetime.utcnow() - oldest).total_seconds()) if oldest else 0,
        'jobs': [j.to_dict() for j in PcrJob.query.all()],
    }


def reconcile(session=None):
    """Requeue and commit retained operations before delivery can resume."""
    cfg = config()
    if not cfg['enabled']:
        return {'resent': 0, 'gaps': []}
    sess = session or db.session
    with _delivery_transaction(sess):
        return _reconcile(cfg, sess)


def _reconcile(cfg, sess):
    since = _iso(datetime.now(timezone.utc) - timedelta(hours=26))
    r = _request(cfg, 'GET', f'/jobs?updated_since={since}&limit=500', None)
    r.raise_for_status()
    resent = 0
    gaps = []
    for entry in r.json().get('jobs', []):
        job = sess.query(PcrJob).filter_by(
            cad_job_id=entry.get('cad_job_id')).first()
        last_seq = entry.get('last_seq') or 0
        if job is None or job.seq <= last_seq:
            continue
        events = (sess.query(OutboxEvent)
                  .filter(OutboxEvent.incident_id == job.incident_id,
                          OutboxEvent.event_type.like(PCR_EVENT_PREFIX + '%'))
                  .order_by(OutboxEvent.id).all())
        missing = []
        for event in events:
            seq = event.payload().get('seq')
            if seq is not None and last_seq < seq <= job.seq:
                missing.append((seq, event))
        if (len(missing) != job.seq - last_seq or
                any(seq != expected for expected, (seq, _) in
                    enumerate(missing, start=last_seq + 1))):
            gaps.append({'cad_job_id': job.cad_job_id, 'remote_seq': last_seq,
                         'local_seq': job.seq})
            continue
        replay = [event for _, event in missing
                  if event.status != OutboxEvent.STATUS_PENDING]
        for event in replay:
            event.status = OutboxEvent.STATUS_PENDING
            event.published_at = None
            event.retry_count = 0
            event.next_attempt_at = None
            event.last_error = None
        if replay:
            job.status = 'PENDING'
            resent += 1
    return {'resent': resent, 'gaps': gaps}


# -------------------------------------------------------------------- worker

def run_worker(app, stop_flag=None):
    """Background loop; started by app.py when PCR_ENABLED=1."""
    poll = config()['poll_seconds']
    with app.app_context():
        logger.info('PCR delivery worker started (poll=%ss)', poll)
        while not (stop_flag and stop_flag.is_set()):
            try:
                deliver_pending()
            except Exception:
                logger.exception('PCR delivery pass failed')
            time.sleep(poll)
