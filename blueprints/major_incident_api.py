"""Major-incident workspace API (design section 15), under /api/core."""
import json

from flask import Blueprint, Response as FlaskResponse, jsonify, request
from flask_login import current_user, login_required

from extensions import db
from models import Permission
from utils.decorators import permission_required
from core import major_incident as mi_service
from core import service
from core.models import MajorIncident, MajorIncidentMessage
from blueprints.core_api import _commit, _err

major_incident_api = Blueprint('major_incident_api', __name__)


def _body():
    return request.get_json(silent=True) or {}


def _run(fn, status=200, key=None):
    try:
        result = fn()
    except service.CoreError as e:
        db.session.rollback()
        return _err(e)
    commit_err = _commit()
    if commit_err:
        return commit_err
    payload = {'success': True}
    if key:
        payload[key] = result
    return jsonify(payload), status


def _can_view_intakes():
    return current_user.can(Permission.CREATE_INCIDENT)


@major_incident_api.route('/major-incidents', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def list_major_incidents():
    query = MajorIncident.query
    if request.args.get('include_stood_down') not in ('1', 'true'):
        query = query.filter(MajorIncident.status.in_(MajorIncident.OPEN_STATES))
    return jsonify({'success': True, 'major_incidents': [
        m.to_dict() for m in query.order_by(MajorIncident.activated_at.desc())]})


@major_incident_api.route('/incidents/<int:incident_id>/major-incident',
                          methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def incident_major_incident(incident_id):
    mi = MajorIncident.query.filter_by(incident_id=incident_id).first()
    return jsonify({'success': True,
                    'major_incident': mi.to_dict() if mi else None})


@major_incident_api.route('/incidents/<int:incident_id>/major-incident',
                          methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def activate_major_incident(incident_id):
    data = _body()
    return _run(lambda: mi_service.activate(
        incident_id, current_user, name=data.get('name'),
        coordination_channel=data.get('coordination_channel'),
        reason=data.get('reason')).to_dict(), 201, 'major_incident')


@major_incident_api.route('/major-incidents/<int:mi_id>', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def get_workspace(mi_id):
    try:
        data = mi_service.workspace(mi_id, include_intakes=_can_view_intakes())
    except service.CoreError as e:
        return _err(e)
    return jsonify({'success': True, 'workspace': data})


@major_incident_api.route('/major-incidents/<int:mi_id>', methods=['PATCH'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def update_major_incident(mi_id):
    data = _body()
    version = data.pop('row_version', None)
    if version is None:
        return jsonify({'success': False, 'message': 'row_version is required '
                        'for optimistic concurrency'}), 400
    return _run(lambda: mi_service.update(
        mi_id, data, current_user, version).to_dict(), key='major_incident')


@major_incident_api.route('/major-incidents/<int:mi_id>/roles', methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def assign_role(mi_id):
    d = _body()
    return _run(lambda: mi_service.assign_role(
        mi_id, d.get('role'), d.get('holder_name'), current_user,
        unit_id=d.get('unit_id'), user_id=d.get('user_id'),
        agency=d.get('agency'), contact=d.get('contact'),
        role_label=d.get('role_label')).to_dict(), 201, 'role')


@major_incident_api.route('/major-incident-roles/<int:role_id>/relieve',
                          methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def relieve_role(role_id):
    return _run(lambda: mi_service.relieve_role(
        role_id, current_user, note=_body().get('note')).to_dict(), key='role')


@major_incident_api.route('/major-incidents/<int:mi_id>/locations',
                          methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def set_location(mi_id):
    d = _body()
    return _run(lambda: mi_service.set_location(
        mi_id, d.get('kind'), d.get('name'), current_user,
        latitude=d.get('latitude'), longitude=d.get('longitude'),
        radius_m=d.get('radius_m'),
        description=d.get('description')).to_dict(), 201, 'location')


@major_incident_api.route('/major-incident-locations/<int:location_id>/close',
                          methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def close_location(location_id):
    return _run(lambda: mi_service.close_location(
        location_id, current_user).to_dict(), key='location')


@major_incident_api.route('/major-incidents/<int:mi_id>/units', methods=['POST'])
@login_required
@permission_required(Permission.ASSIGN_UNITS)
def transfer_units(mi_id):
    d = _body()
    return _run(lambda: [r.to_dict() for r in mi_service.transfer_units(
        mi_id, d.get('unit_ids'), current_user, role=d.get('role', 'support'),
        reason=d.get('reason'), release_other=bool(d.get('release_other')),
        override_reason=d.get('override_reason'))], 201, 'responses')


@major_incident_api.route('/major-incidents/<int:mi_id>/messages',
                          methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def log_message(mi_id):
    d = _body()
    return _run(lambda: mi_service.log_message(
        mi_id, d.get('kind', MajorIncidentMessage.KIND_COMMUNICATION),
        d.get('source'), d.get('text'), current_user,
        source_ref=d.get('source_ref'), direction=d.get('direction', 'IN'),
        resource_type=d.get('resource_type'),
        quantity=d.get('quantity')).to_dict(), 201, 'message')


@major_incident_api.route('/major-incident-messages/<int:message_id>/request-status',
                          methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def update_resource_request(message_id):
    d = _body()
    return _run(lambda: mi_service.update_resource_request(
        message_id, d.get('status'), current_user,
        note=d.get('note')).to_dict(), key='message')


@major_incident_api.route('/major-incidents/<int:mi_id>/casualties',
                          methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def update_casualties(mi_id):
    d = _body()
    return _run(lambda: mi_service.update_casualties(
        mi_id, d.get('counts'), current_user, mode=d.get('mode', 'set'),
        note=d.get('note'), source=d.get('source')).to_dict(),
        key='major_incident')


@major_incident_api.route('/major-incidents/<int:mi_id>/related-calls',
                          methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def related_calls(mi_id):
    try:
        calls = mi_service.pending_related_calls(
            mi_id, include_intakes=_can_view_intakes())
    except service.CoreError as e:
        return _err(e)
    return jsonify({'success': True, 'related_calls': calls})


@major_incident_api.route('/major-incidents/<int:mi_id>/candidate-units',
                          methods=['GET'])
@login_required
@permission_required(Permission.ASSIGN_UNITS)
def candidate_units(mi_id):
    try:
        rows = mi_service.candidate_units(mi_id)
    except service.CoreError as e:
        return _err(e)
    return jsonify({'success': True, 'units': rows})


@major_incident_api.route('/major-incidents/<int:mi_id>/demobilisation',
                          methods=['POST'])
@login_required
@permission_required(Permission.ASSIGN_UNITS)
def start_demobilisation(mi_id):
    return _run(lambda: mi_service.start_demobilisation(
        mi_id, current_user, reason=_body().get('reason')).to_dict(),
        key='major_incident')


@major_incident_api.route('/major-incidents/<int:mi_id>/demobilise',
                          methods=['POST'])
@login_required
@permission_required(Permission.ASSIGN_UNITS)
def demobilise_units(mi_id):
    d = _body()
    return _run(lambda: mi_service.demobilise_units(
        mi_id, d.get('unit_ids'), current_user, reason=d.get('reason')),
        key='results')


@major_incident_api.route('/major-incidents/<int:mi_id>/stand-down',
                          methods=['POST'])
@login_required
@permission_required(Permission.EDIT_INCIDENT)
def stand_down(mi_id):
    return _run(lambda: mi_service.stand_down(
        mi_id, current_user, note=_body().get('note')).to_dict(),
        key='major_incident')


@major_incident_api.route('/major-incidents/<int:mi_id>/export', methods=['GET'])
@login_required
@permission_required(Permission.EXPORT_INCIDENTS)
def export_major_incident(mi_id):
    try:
        data = mi_service.export(mi_id, include_intakes=_can_view_intakes())
    except service.CoreError as e:
        return _err(e)
    body = json.dumps(data, indent=2, default=str)
    name = f"major-incident-{data['incident']['incident_number'] or mi_id}.json"
    return FlaskResponse(body, mimetype='application/json', headers={
        'Content-Disposition': f'attachment; filename="{name}"'})
