"""CAD Core API: shared services for Call Taker, Event and Main.

All endpoints perform state changes through core.service, which wraps each
command, its chronology entries and its outbox events in one transaction.
"""
import logging

from flask import Blueprint, jsonify, request, current_app
from flask_login import login_required, current_user

from extensions import csrf, db, limiter
from models import Permission, Incident
from utils.csv_export import spreadsheet_safe
from utils.decorators import permission_required
from utils.rate_limiting import console_rate_limit, get_operator_limiter_key
from core import geo, service
from core.models import (Alert, EventLocationPack, EventWorkspace, Intake,
                         OperatorAssignment, Response, UrgentMessage,
                         ChronologyEntry)
from core import chronology

logger = logging.getLogger(__name__)

core_api = Blueprint('core_api', __name__)


def _err(exc):
    return jsonify({'success': False, 'message': str(exc)}), exc.status


def _commit():
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.exception('core_api commit failed')
        return jsonify({'success': False, 'message': f'Commit failed: {e}'}), 500
    return None


def _row_dict(row):
    """Serialize an Incident.query.all() row: the custom IncidentQuery uses
    with_entities, so rows are keyed tuples without to_dict."""
    if hasattr(row, 'to_dict'):
        return row.to_dict()
    return dict(row._mapping)


# ---------------------------------------------------------------------------
# Event workspaces and location packs
# ---------------------------------------------------------------------------

@core_api.route('/events', methods=['GET'])
@login_required
def list_events():
    status = request.args.get('status')
    query = EventWorkspace.query
    if status:
        query = query.filter_by(status=status)
    return jsonify({'success': True,
                    'events': [w.to_dict() for w in
                               query.order_by(EventWorkspace.name).all()]})


@core_api.route('/events', methods=['POST'])
@login_required
@permission_required(Permission.ADMIN)
def create_event():
    data = request.get_json(silent=True) or {}
    if not data.get('code') or not data.get('name'):
        return jsonify({'success': False,
                        'message': 'code and name are required'}), 400
    try:
        workspace = service.create_event_workspace(data, actor=current_user)
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'event': workspace.to_dict()}), 201


@core_api.route('/events/<int:event_id>/status', methods=['POST'])
@login_required
@permission_required(Permission.ADMIN)
def set_event_status(event_id):
    data = request.get_json(silent=True) or {}
    try:
        workspace = service.set_event_workspace_status(
            event_id, data.get('status'), actor=current_user)
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'event': workspace.to_dict()})


@core_api.route('/events/<int:event_id>/packs/import', methods=['POST'])
@login_required
@permission_required(Permission.ADMIN)
def import_location_pack(event_id):
    """Stage a CSV location pack for validation and preview."""
    data = request.get_json(silent=True) or {}
    csv_text = data.get('csv')
    if csv_text is None and request.files:
        uploaded = request.files.get('file')
        if uploaded is not None:
            csv_text = uploaded.read().decode('utf-8', errors='replace')
            data['filename'] = uploaded.filename
    if not csv_text:
        return jsonify({'success': False,
                        'message': 'Provide CSV content as {"csv": ...} or '
                                   'a file upload'}), 400
    try:
        pack, stats = service.stage_location_pack(
            event_id, csv_text, source_filename=data.get('filename'),
            actor=current_user)
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'pack': pack.to_dict(),
                    'preview': stats}), 201


@core_api.route('/packs/<int:pack_id>', methods=['GET'])
@login_required
def get_pack(pack_id):
    pack = EventLocationPack.query.get_or_404(pack_id)
    result = pack.to_dict()
    result['locations'] = [loc.to_dict() for loc in pack.locations.all()]
    return jsonify({'success': True, 'pack': result})


@core_api.route('/packs/<int:pack_id>/activate', methods=['POST'])
@login_required
@permission_required(Permission.ADMIN)
def activate_pack(pack_id):
    try:
        pack = service.activate_location_pack(pack_id, actor=current_user)
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'pack': pack.to_dict()})


@core_api.route('/events/<int:event_id>/locations', methods=['GET'])
@login_required
def event_locations(event_id):
    locations = service.active_event_locations(event_id)
    return jsonify({'success': True,
                    'locations': [loc.to_dict() for loc in locations]})


@core_api.route('/events/<int:event_id>/resolve-response', methods=['GET'])
@login_required
def resolve_response(event_id):
    result = service.resolve_event_response(
        event_id,
        map_reference=request.args.get('map_reference'),
        response_area=request.args.get('response_area'),
        event_location_id=request.args.get('event_location_id', type=int))
    db.session.commit()
    return jsonify({'success': True, 'resolution': result})


# ---------------------------------------------------------------------------
# Intakes (CAD - Call Taker)
# ---------------------------------------------------------------------------

@core_api.route('/intakes', methods=['GET'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def list_intakes():
    state = request.args.get('state')
    query = Intake.query
    if state:
        query = query.filter_by(state=state)
    return jsonify({'success': True,
                    'intakes': [i.to_dict() for i in
                                query.order_by(Intake.created_at.desc())
                                .limit(200).all()]})


@core_api.route('/intakes', methods=['POST'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def create_intake():
    data = request.get_json(silent=True) or {}
    intake = service.create_intake(data, actor=current_user)
    duplicates = service.suggest_intake_duplicates(intake.id)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'intake': intake.to_dict(),
                    'duplicate_candidates': duplicates}), 201


@core_api.route('/intakes/<int:intake_id>', methods=['GET'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def get_intake(intake_id):
    intake = Intake.query.get_or_404(intake_id)
    result = intake.to_dict()
    result['alerts'] = [a.to_dict() for a in
                        service.applicable_alerts(intake)]
    result['duplicate_candidates'] = service.suggest_intake_duplicates(
        intake_id)
    return jsonify({'success': True, 'intake': result})


@core_api.route('/intakes/<int:intake_id>', methods=['PATCH'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def update_intake(intake_id):
    data = request.get_json(silent=True) or {}
    try:
        intake = service.update_intake(
            intake_id, data, actor=current_user,
            expected_version=data.get('row_version'))
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'intake': intake.to_dict()})


@core_api.route('/intakes/<int:intake_id>/route', methods=['POST'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def route_intake(intake_id):
    data = request.get_json(silent=True) or {}
    target = data.get('target')
    if not target:
        return jsonify({'success': False,
                        'message': "target is required ('MAIN' or an "
                                   'event workspace id)'}), 400
    try:
        intake, incident = service.route_intake(
            intake_id, target, actor=current_user)
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'intake': intake.to_dict(),
                    'incident': incident.to_dict()}), 201


@core_api.route('/intakes/<int:intake_id>/close', methods=['POST'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def close_intake(intake_id):
    data = request.get_json(silent=True) or {}
    try:
        intake = service.close_intake(
            intake_id, data.get('state'), reason=data.get('reason'),
            actor=current_user)
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'intake': intake.to_dict()})


@core_api.route('/intakes/<int:intake_id>/transfer', methods=['POST'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def transfer_intake(intake_id):
    intake = Intake.query.get_or_404(intake_id)
    data = request.get_json(silent=True) or {}
    try:
        transfer = service.offer_transfer(
            intake, data.get('to_user_id'), actor=current_user,
            reason=data.get('reason'), handover_note=data.get('handover_note'))
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'transfer': transfer.to_dict()}), 201


# ---------------------------------------------------------------------------
# Incidents: updates, urgent messages, escalation, transfer, closure
# ---------------------------------------------------------------------------

@core_api.route('/incidents/<int:incident_id>', methods=['PATCH'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def update_incident(incident_id):
    data = request.get_json(silent=True) or {}
    expected_version = data.pop('row_version', None)
    if expected_version is None:
        return jsonify({'success': False,
                        'message': 'row_version is required for optimistic '
                                   'concurrency'}), 400
    try:
        incident = service.update_incident_fields(
            incident_id, data, actor=current_user,
            expected_version=expected_version,
            source_application=data.pop('_source_application', 'MAIN'))
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'incident': incident.to_dict()})


@core_api.route('/incidents/<int:incident_id>/coordinates', methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def set_incident_coordinates(incident_id):
    """Set, correct or clear the fixed incident pin (audited in chronology).

    Body: row_version, and either coordinates (text in decimal/DMS/DDM),
    latitude+longitude, or clear=true. Optional source, accuracy_m.
    """
    data = request.get_json(silent=True) or {}
    expected_version = data.get('row_version')
    if expected_version is None:
        return jsonify({'success': False,
                        'message': 'row_version is required for optimistic '
                                   'concurrency'}), 400
    if not data.get('clear') and not (data.get('coordinates') or (
            data.get('latitude') is not None and
            data.get('longitude') is not None)):
        return jsonify({'success': False,
                        'message': 'coordinates or latitude/longitude '
                                   'required'}), 400
    try:
        incident = service.set_incident_coordinates(
            incident_id, actor=current_user,
            expected_version=expected_version,
            coordinates=None if data.get('clear') else data.get('coordinates'),
            latitude=None if data.get('clear') else data.get('latitude'),
            longitude=None if data.get('clear') else data.get('longitude'),
            source=data.get('source') or 'manual',
            accuracy_m=data.get('accuracy_m'),
            source_application=data.get('source_application') or 'MAIN')
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    result = incident.to_dict()
    result['coordinate_formats'] = geo.formats(incident.latitude,
                                               incident.longitude)
    return jsonify({'success': True, 'incident': result})


@core_api.route('/geo/parse', methods=['GET'])
@login_required
def parse_coordinates():
    try:
        lat, lon = geo.parse(request.args.get('q'))
    except geo.CoordinateError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    return jsonify({'success': True, 'latitude': lat, 'longitude': lon,
                    'formats': geo.formats(lat, lon)})


@core_api.route('/map/reference-locations', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def map_reference_locations():
    """Fixed reference points: active event-pack locations and the
    location register. Optional event_workspace_id narrows pack points."""
    from models import Location
    points = []
    ws_id = request.args.get('event_workspace_id', type=int)
    workspaces = ([ws_id] if ws_id else
                  [w.id for w in EventWorkspace.query.filter(
                      EventWorkspace.status == EventWorkspace.STATUS_ACTIVE
                  ).all()])
    for wid in workspaces:
        for loc in service.active_event_locations(wid):
            if loc.latitude is None or loc.longitude is None:
                continue
            points.append({
                'kind': 'event_location', 'id': loc.id,
                'event_workspace_id': loc.event_workspace_id,
                'name': loc.location_name,
                'map_reference': loc.map_reference,
                'response_area': loc.response_area,
                'latitude': loc.latitude, 'longitude': loc.longitude})
    if request.args.get('include_register', '1') == '1':
        for loc in Location.query.filter_by(active=True).limit(500).all():
            points.append({
                'kind': 'location', 'id': loc.id, 'name': loc.name,
                'type': loc.type, 'address': loc.address,
                'latitude': loc.latitude, 'longitude': loc.longitude})
    return jsonify({'success': True, 'locations': points,
                    'count': len(points)})


@core_api.route('/incidents/<int:incident_id>/alerts', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def incident_alerts(incident_id):
    incident = Incident.query.get_or_404(incident_id)
    return jsonify({'success': True, 'alerts': [
        a.to_dict() for a in service.applicable_alerts(incident)]})


@core_api.route('/incidents/<int:incident_id>/chronology', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def incident_chronology(incident_id):
    Incident.query.get_or_404(incident_id)
    newest_first = request.args.get('order', 'asc') == 'desc'
    filters = {}
    for key in ('action_type', 'severity', 'entity_type'):
        if request.args.get(key):
            filters[key] = request.args.get(key)
    if request.args.get('actor_user_id'):
        filters['actor_user_id'] = request.args.get('actor_user_id', type=int)
    if request.args.get('intake_id'):
        filters['intake_id'] = request.args.get('intake_id', type=int)
    include_sensitive = current_user.can(Permission.ADMIN) and \
        request.args.get('include_sensitive') == 'true'
    entries = chronology.history(incident_id, newest_first=newest_first,
                                 filters=filters)
    return jsonify({'success': True,
                    'filtered': bool(filters),
                    'entries': [e.to_dict(include_sensitive=include_sensitive)
                                for e in entries]})


@core_api.route('/incidents/<int:incident_id>/urgent-messages',
                methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def add_urgent_message(incident_id):
    data = request.get_json(silent=True) or {}
    if not data.get('message'):
        return jsonify({'success': False,
                        'message': 'message is required'}), 400
    try:
        urgent = service.add_urgent_message(
            incident_id, data['message'], actor=current_user,
            intake_id=data.get('intake_id'))
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'urgent_message': urgent.to_dict()}), 201


@core_api.route('/urgent-messages/<int:urgent_id>/acknowledge',
                methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def acknowledge_urgent(urgent_id):
    try:
        urgent = service.acknowledge_urgent_message(urgent_id,
                                                  actor=current_user)
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'urgent_message': urgent.to_dict()})


@core_api.route('/incidents/<int:incident_id>/escalate', methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def escalate_incident(incident_id):
    data = request.get_json(silent=True) or {}
    try:
        incident = service.escalate_to_main(
            incident_id, data.get('mode'), data.get('reason'),
            actor=current_user)
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'incident': incident.to_dict()})


@core_api.route('/incidents/<int:incident_id>/responses', methods=['POST'])
@login_required
@permission_required(Permission.ASSIGN_UNITS)
def assign_unit(incident_id):
    data = request.get_json(silent=True) or {}
    if not data.get('unit_id'):
        return jsonify({'success': False,
                        'message': 'unit_id is required'}), 400
    try:
        response = service.assign_unit(
            incident_id, data['unit_id'], actor=current_user,
            role=data.get('role', 'primary'),
            override_reason=data.get('override_reason'))
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'response': response.to_dict()}), 201


@core_api.route('/responses/<int:response_id>/status', methods=['PATCH'])
@login_required
@permission_required(Permission.ASSIGN_UNITS)
def update_response_status(response_id):
    data = request.get_json(silent=True) or {}
    if not data.get('status'):
        return jsonify({'success': False,
                        'message': 'status is required'}), 400
    try:
        response = service.update_response_status(
            response_id, data['status'], actor=current_user,
            reason=data.get('reason'),
            retrospective=bool(data.get('retrospective')))
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'response': response.to_dict()})


@core_api.route('/incidents/<int:incident_id>/transfer', methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def transfer_incident(incident_id):
    incident = Incident.query.get_or_404(incident_id)
    data = request.get_json(silent=True) or {}
    try:
        transfer = service.offer_transfer(
            incident, data.get('to_user_id'), actor=current_user,
            reason=data.get('reason'), handover_note=data.get('handover_note'))
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'transfer': transfer.to_dict()}), 201


@core_api.route('/transfers/<int:transfer_id>/resolve', methods=['POST'])
@login_required
def resolve_transfer(transfer_id):
    data = request.get_json(silent=True) or {}
    try:
        transfer = service.resolve_transfer(
            transfer_id, bool(data.get('accept')), actor=current_user)
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'transfer': transfer.to_dict()})


@core_api.route('/incidents/<int:incident_id>/duplicates', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def duplicate_candidates(incident_id):
    try:
        matches = service.suggest_duplicates(
            incident_id,
            window_minutes=request.args.get('window_minutes', 60, type=int))
    except service.CoreError as e:
        return _err(e)
    db.session.commit()
    return jsonify({'success': True, 'candidates': matches})


@core_api.route('/incidents/<int:incident_id>/link', methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def link_incident(incident_id):
    data = request.get_json(silent=True) or {}
    try:
        link = service.link_incidents(
            incident_id, data.get('related_incident_id'),
            data.get('relationship', 'related'), actor=current_user,
            reason=data.get('reason'))
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'link_id': link.id}), 201


@core_api.route('/incidents/<int:incident_id>/cancel-duplicate',
                methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT | Permission.CLOSE_INCIDENT)
def cancel_duplicate(incident_id):
    data = request.get_json(silent=True) or {}
    if not data.get('surviving_incident_id'):
        return jsonify({'success': False,
                        'message': 'surviving_incident_id is required'}), 400
    try:
        incident = service.cancel_as_duplicate(
            incident_id, data['surviving_incident_id'], actor=current_user,
            reason=data.get('reason'))
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'incident': incident.to_dict()})


@core_api.route('/incidents/<int:incident_id>/close', methods=['POST'])
@login_required
@permission_required(Permission.CLOSE_INCIDENT)
def close_incident(incident_id):
    data = request.get_json(silent=True) or {}
    try:
        incident = service.close_incident(
            incident_id, data.get('outcome'), data.get('closure_note'),
            actor=current_user)
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'incident': incident.to_dict()})


@core_api.route('/incidents/<int:incident_id>/reopen', methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def reopen_incident(incident_id):
    data = request.get_json(silent=True) or {}
    try:
        incident = service.reopen_incident(
            incident_id, data.get('reason'), actor=current_user)
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'incident': incident.to_dict()})


@core_api.route('/alerts/<int:alert_id>/acknowledge', methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def acknowledge_alert(alert_id):
    data = request.get_json(silent=True) or {}
    try:
        ack = service.acknowledge_alert(
            alert_id, data.get('incident_id'), data.get('result'),
            actor=current_user, note=data.get('note'))
    except service.CoreError as e:
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True,
                    'acknowledgement': ack.to_dict()}), 201


# ---------------------------------------------------------------------------
# Code sets and outbox (read-only views)
# ---------------------------------------------------------------------------

@core_api.route('/code-sets', methods=['GET'])
@login_required
def list_code_sets():
    from core.models import CodeSet
    return jsonify({'success': True,
                    'code_sets': [cs.to_dict() for cs in
                                  CodeSet.query.filter_by(active=True).all()]})


@core_api.route('/outbox', methods=['GET'])
@login_required
@permission_required(Permission.ADMIN)
def list_outbox():
    from core.models import OutboxEvent
    status = request.args.get('status', 'PENDING')
    events = (OutboxEvent.query.filter_by(status=status)
              .order_by(OutboxEvent.occurred_at.asc()).limit(200).all())
    return jsonify({'success': True,
                    'events': [e.to_dict() for e in events]})


# ---------------------------------------------------------------------------
# PCR integration (spec: PCR CAD integration API v0.1)
# ---------------------------------------------------------------------------

@core_api.route('/integrations/pcr/status', methods=['GET'])
@login_required
@permission_required(Permission.ADMIN)
def pcr_status():
    from core import pcr
    return jsonify({'success': True, **pcr.queue_stats()})


@core_api.route('/integrations/pcr/flush', methods=['POST'])
@login_required
@permission_required(Permission.ADMIN)
def pcr_flush():
    """Deliver due pending PCR outbox messages now."""
    from core import pcr
    return jsonify({'success': True, **pcr.deliver_pending(limit=200)})


@core_api.route('/integrations/pcr/reconcile', methods=['POST'])
@login_required
@permission_required(Permission.ADMIN)
def pcr_reconcile():
    """Requeue retained operations for PCR jobs whose remote sequence lags."""
    from core import pcr
    try:
        result = pcr.reconcile()
    except Exception as exc:
        return jsonify({'success': False, 'message': str(exc)}), 502
    return jsonify({'success': True, **result})


@core_api.route('/integrations/pcr/health', methods=['GET'])
@login_required
@permission_required(Permission.ADMIN)
def pcr_health():
    """Verify connectivity and API key against PCR GET /health."""
    from core import pcr
    try:
        result = pcr.check_health()
    except Exception as exc:
        return jsonify({'success': False, 'message': str(exc)}), 502
    return jsonify({'success': result.get('ok', False), **result}), (
        200 if result.get('ok') else 502)


@core_api.route('/integrations/pcr/webhook', methods=['POST'])
@csrf.exempt
def pcr_webhook():
    """Receive signed Phase 2 PCR -> CAD callbacks (spec section 10)."""
    from core import pcr
    body, status, extra_headers = pcr.handle_webhook(
        request.get_data(cache=True), request.headers)
    resp = jsonify(body)
    for k, v in extra_headers.items():
        resp.headers[k] = v
    return resp, status


# ---------------------------------------------------------------------------
# CrewLink integration (read-only events, teams/units & roster sync)
# ---------------------------------------------------------------------------

@core_api.route('/integrations/crewlink/status', methods=['GET'])
@login_required
@permission_required(Permission.ADMIN)
def crewlink_status():
    from core import crewlink
    return jsonify({'success': True, **crewlink.status_summary()})


@core_api.route('/integrations/crewlink/health', methods=['GET'])
@login_required
@permission_required(Permission.ADMIN)
def crewlink_health():
    from core import crewlink
    try:
        result = crewlink.check_health()
    except Exception as exc:
        return jsonify({'success': False, 'message': str(exc)}), 502
    return jsonify({'success': result.get('ok', False), **result}), (
        200 if result.get('ok') else 502)


@core_api.route('/integrations/crewlink/events', methods=['GET'])
@login_required
@permission_required(Permission.ADMIN)
def crewlink_list_events():
    from core import crewlink
    try:
        events = crewlink.fetch_events(
            status=request.args.get('status'),
            from_date=request.args.get('from'),
            to_date=request.args.get('to'),
        )
    except Exception as exc:
        return jsonify({'success': False, 'message': str(exc)}), 502
    return jsonify({'success': True, 'events': events})


@core_api.route('/integrations/crewlink/sync/events', methods=['POST'])
@login_required
@permission_required(Permission.ADMIN)
def crewlink_sync_events():
    from core import crewlink
    data = request.get_json(silent=True) or {}
    try:
        result = crewlink.sync_events(
            status=data.get('status'),
            from_date=data.get('from'),
            to_date=data.get('to'),
        )
    except Exception as exc:
        return jsonify({'success': False, 'message': str(exc)}), 502
    return jsonify({'success': True, **result})


@core_api.route('/integrations/crewlink/sync/event/<event_key>', methods=['POST'])
@login_required
@permission_required(Permission.ADMIN)
def crewlink_sync_event_roster(event_key):
    from core import crewlink
    data = request.get_json(silent=True) or {}
    create_units = data.get('create_units', True)
    try:
        result = crewlink.sync_event_roster(
            event_key, create_units=bool(create_units))
    except Exception as exc:
        return jsonify({'success': False, 'message': str(exc)}), 502
    return jsonify({'success': True, **result})


@core_api.route('/integrations/crewlink/roster', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_UNITS)
def crewlink_roster():
    from core.models import CrewLinkRosterEntry
    q = CrewLinkRosterEntry.query
    ws_id = request.args.get('event_workspace_id', type=int)
    unit_id = request.args.get('unit_id', type=int)
    if ws_id:
        q = q.filter_by(event_workspace_id=ws_id)
    if unit_id:
        q = q.filter_by(unit_id=unit_id)
    rows = q.order_by(CrewLinkRosterEntry.team_name, CrewLinkRosterEntry.scope_rank.desc()).all()
    return jsonify({'success': True, 'roster': [r.to_dict() for r in rows]})


# ---------------------------------------------------------------------------
# Queues, search and export (Phase 1 main-MVP surface)
# ---------------------------------------------------------------------------

@core_api.route('/incidents', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
@limiter.limit(console_rate_limit, key_func=get_operator_limiter_key)
def list_incidents():
    """Incident queue with filters.

    Query params: lifecycle_status, owning_application, event_workspace_id,
    priority, open (1 => not closed/cancelled), limit (default 50, max 200).
    """
    query = Incident.query
    if request.args.get('open') == '1':
        query = query.filter(Incident.lifecycle_status.notin_(
            ('CLOSED', 'CANCELLED', 'DUPLICATE_CANCELLED')))
    for arg, col in (('lifecycle_status', Incident.lifecycle_status),
                     ('owning_application', Incident.owning_application),
                     ('event_workspace_id', Incident.event_workspace_id),
                     ('priority', Incident.priority)):
        value = request.args.get(arg)
        if value:
            query = query.filter(col == value)
    limit = min(int(request.args.get('limit', 50)), 200)
    incidents = query.order_by(Incident.created_at.desc()).limit(limit).all()
    return jsonify({'success': True,
                    'incidents': [_row_dict(i) for i in incidents],
                    'count': len(incidents)})


@core_api.route('/incidents/search', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def search_incidents():
    """Free-text search over number, location, caller, description."""
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify({'success': False,
                        'message': 'q must be at least 2 characters'}), 400
    like = f'%{q}%'
    incidents = (Incident.query.filter(
        db.or_(Incident.incident_number.like(like),
               Incident.location.like(like),
               Incident.caller.like(like),
               Incident.description.like(like)))
        .order_by(Incident.created_at.desc()).limit(50).all())
    return jsonify({'success': True,
                    'incidents': [_row_dict(i) for i in incidents]})


@core_api.route('/queue', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
@limiter.limit(console_rate_limit, key_func=get_operator_limiter_key)
def dispatch_queue():
    """Dispatcher's queue summary: unassigned + in-flight per workspace."""
    unassigned = (Incident.query
                  .filter(Incident.lifecycle_status.in_(('NEW', 'PENDING')))
                  .order_by(Incident.priority.desc(),
                            Incident.created_at.asc()).all())
    inflight = (Incident.query
                .filter(Incident.lifecycle_status.in_(
                    ('ASSIGNED', 'DISPATCHED', 'EN_ROUTE', 'ON_SCENE')))
                .order_by(Incident.created_at.asc()).all())
    urgent = Incident.query.filter_by(urgent_update=True).filter(
        Incident.lifecycle_status.notin_(
            ('CLOSED', 'CANCELLED', 'DUPLICATE_CANCELLED'))).all()
    return jsonify({'success': True,
                    'unassigned': [_row_dict(i) for i in unassigned],
                    'in_flight': [_row_dict(i) for i in inflight],
                    'urgent': [_row_dict(i) for i in urgent]})


@core_api.route('/incidents/<int:incident_id>/export', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def export_incident(incident_id):
    """Export the incident and related records the operator may access."""
    incident = Incident.query.get_or_404(incident_id)
    intakes = []
    if current_user.can(Permission.CREATE_INCIDENT):
        intakes = [intake.to_dict() for intake in
                   Intake.query.filter_by(incident_id=incident.id).all()]
    bundle = {
        'incident': incident.to_dict(),
        'chronology': [e.to_dict() for e in
                       chronology.history(incident_id, newest_first=False)],
        'responses': [r.to_dict() for r in
                      Response.query.filter_by(incident_id=incident_id).all()],
        'intakes': intakes,
        'urgent_messages': [u.to_dict() for u in
                            UrgentMessage.query.filter_by(
                                incident_id=incident_id).all()],
    }
    return jsonify({'success': True, 'bundle': bundle})


# ---------------------------------------------------------------------------
# Reporting exports (Phase 4)
# ---------------------------------------------------------------------------

import csv as _csv
import io as _io
from flask import Response as _FlaskResponse


def _csv_response(filename, header, rows):
    buf = _io.StringIO()
    w = _csv.writer(buf)
    w.writerow(header)
    w.writerows([spreadsheet_safe(c) for c in row] for row in rows)
    return _FlaskResponse(
        buf.getvalue(), mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'})


@core_api.route('/incidents.csv', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def export_incidents_csv():
    """CSV export of the incident list; same filters as GET /incidents."""
    query = Incident.query
    if request.args.get('open') == '1':
        query = query.filter(Incident.lifecycle_status.notin_(
            ('CLOSED', 'CANCELLED', 'DUPLICATE_CANCELLED')))
    for arg, col in (('lifecycle_status', Incident.lifecycle_status),
                     ('owning_application', Incident.owning_application),
                     ('event_workspace_id', Incident.event_workspace_id),
                     ('priority', Incident.priority)):
        value = request.args.get(arg)
        if value:
            query = query.filter(col == value)
    limit = min(int(request.args.get('limit', 1000)), 5000)
    incidents = query.order_by(Incident.created_at.desc()).limit(limit).all()
    return _csv_response(
        'incidents.csv',
        ['id', 'incident_number', 'priority', 'lifecycle_status',
         'owning_application', 'location', 'caller', 'callback_number',
         'description', 'escalation_mode', 'escalated_at', 'closure_outcome',
         'created_at', 'closed_at'],
        [[i.incident_id if hasattr(i, 'incident_id') else i.id,
          i.incident_number, i.priority, i.lifecycle_status,
          i.owning_application, i.location, i.caller, i.callback_number,
          i.description, i.escalation_mode, i.escalated_at, i.closure_outcome,
          i.created_at, i.closed_at] for i in incidents])


@core_api.route('/incidents/<int:incident_id>/chronology.csv', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def export_chronology_csv(incident_id):
    """CSV export of one incident's full chronology (append-only audit)."""
    incident = Incident.query.get_or_404(incident_id)
    entries = chronology.history(incident_id, newest_first=False)
    return _csv_response(
        f'incident-{incident_id}-chronology.csv',
        ['seq', 'occurred_at_utc', 'action_type', 'severity', 'summary_text',
         'actor', 'source_application', 'entity_type', 'entity_id',
         'correlation_id'],
        [[e.sequence_no, e.occurred_at_utc, e.action_type, e.severity,
          e.summary_text,
          e.actor.username if e.actor else ('system' if e.actor_is_system else ''),
          e.source_application, e.entity_type, e.entity_id, e.correlation_id]
         for e in entries])


# ---------------------------------------------------------------------------
# Response rules and transfers (Phase 3 depth)
# ---------------------------------------------------------------------------

@core_api.route('/events/<int:event_id>/response-rules', methods=['GET'])
@login_required
def list_response_rules(event_id):
    EventWorkspace.query.get_or_404(event_id)
    from core.models import EventResponseRule
    rules = (EventResponseRule.query
             .filter_by(event_workspace_id=event_id)
             .order_by(EventResponseRule.response_area).all())
    return jsonify({'success': True,
                    'rules': [r.to_dict() for r in rules]})


@core_api.route('/events/<int:event_id>/response-rules', methods=['POST'])
@login_required
@permission_required(Permission.ADMIN)
def create_response_rule(event_id):
    EventWorkspace.query.get_or_404(event_id)
    from core.models import EventResponseRule
    data = request.get_json(silent=True) or {}
    if not (data.get('response_area') or data.get('map_reference')):
        return jsonify({'success': False,
                        'message': 'response_area or map_reference is '
                                   'required'}), 400
    rule = EventResponseRule(
        event_workspace_id=event_id,
        map_reference=data.get('map_reference'),
        response_area=data.get('response_area'),
        primary_responder=data.get('primary_responder'),
        secondary_responder=data.get('secondary_responder'),
        active=True)
    db.session.add(rule)
    db.session.flush()
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'rule': rule.to_dict()}), 201


@core_api.route('/response-rules/<int:rule_id>', methods=['DELETE'])
@login_required
@permission_required(Permission.ADMIN)
def deactivate_response_rule(rule_id):
    from core.models import EventResponseRule
    rule = EventResponseRule.query.get_or_404(rule_id)
    rule.active = False
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'rule': rule.to_dict()})


@core_api.route('/transfers', methods=['GET'])
@login_required
@limiter.limit(console_rate_limit, key_func=get_operator_limiter_key)
def list_transfers():
    """Ownership offers I made or that are waiting on me."""
    rows = (db.session.query(OperatorAssignment)
            .filter(db.or_(OperatorAssignment.to_user_id == current_user.id,
                           OperatorAssignment.from_user_id == current_user.id))
            .order_by(OperatorAssignment.id.desc()).limit(50).all())
    return jsonify({'success': True,
                    'transfers': [t.to_dict() for t in rows]})
