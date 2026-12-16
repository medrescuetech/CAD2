"""REST API for Call Taker structured questioning & triage protocol packs.

Mounted under `/api/core`.
"""
from flask import Blueprint, jsonify, request
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import Incident, Permission
from utils.decorators import permission_required
from core import service, triage
from core.models import Intake, IntakeTriageSession, TriageProtocolPack

triage_api = Blueprint('triage_api', __name__)


def _err(exc):
    return jsonify({'success': False, 'message': str(exc)}), getattr(exc, 'status', 400)


def _commit():
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({'success': False, 'message': 'Database constraint conflict'}), 409
    return None


@triage_api.route('/triage/packs', methods=['GET'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def list_triage_packs():
    triage.ensure_default_packs()
    db.session.commit()
    discipline = request.args.get('discipline')
    active_only = request.args.get('active_only', '1') != '0'
    packs = triage.list_packs(discipline=discipline, active_only=active_only)
    return jsonify({'success': True, 'packs': [p.to_dict() for p in packs]})


@triage_api.route('/triage/packs/<int:pack_id>', methods=['GET'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def get_triage_pack(pack_id):
    pack = db.session.get(TriageProtocolPack, pack_id)
    if pack is None:
        return jsonify({'success': False, 'message': 'Triage protocol pack not found'}), 404
    return jsonify({'success': True, 'pack': pack.to_dict()})


@triage_api.route('/triage/packs', methods=['POST'])
@login_required
@permission_required(Permission.ADMIN)
def import_triage_pack():
    data = request.get_json(silent=True) or {}
    try:
        pack = triage.import_pack(
            data, actor=current_user, activate=bool(data.get('activate')))
    except service.CoreError as exc:
        db.session.rollback()
        return _err(exc)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'pack': pack.to_dict()}), 201


@triage_api.route('/triage/packs/<int:pack_id>/activate', methods=['POST'])
@login_required
@permission_required(Permission.ADMIN)
def activate_triage_pack(pack_id):
    try:
        pack = triage.activate_pack(pack_id, actor=current_user)
    except service.CoreError as exc:
        db.session.rollback()
        return _err(exc)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({'success': True, 'pack': pack.to_dict()})


@triage_api.route('/triage/evaluate', methods=['POST'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def evaluate_triage_preview():
    """Stateless live evaluation as the Call Taker answers questions."""
    data = request.get_json(silent=True) or {}
    pack = None
    if data.get('pack_id'):
        pack = db.session.get(TriageProtocolPack, int(data['pack_id']))
    elif data.get('discipline'):
        triage.ensure_default_packs()
        db.session.commit()
        pack = triage.get_active_pack(data['discipline'])
    if pack is None:
        return jsonify({'success': False, 'message': 'Valid discipline or pack_id is required'}), 400
    result = triage.evaluate_triage(
        pack.definition(),
        complaint_code=data.get('complaint_code'),
        case_entry=data.get('case_entry') or {},
        answers=data.get('answers') or {},
    )
    return jsonify({'success': True, 'pack_id': pack.id, 'evaluation': result})


@triage_api.route('/intakes/<int:intake_id>/triage', methods=['GET'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def get_intake_triage(intake_id):
    intake = db.session.get(Intake, intake_id)
    if intake is None:
        return jsonify({'success': False, 'message': 'Intake not found'}), 404
    session_row = (IntakeTriageSession.query
                   .filter_by(intake_id=intake.id)
                   .first())
    if session_row is None:
        return jsonify({'success': True, 'triage': None})
    pack = db.session.get(TriageProtocolPack, session_row.pack_id)
    evaluation = triage.evaluate_triage(
        pack.definition() if pack else {},
        complaint_code=session_row.complaint_code,
        case_entry=session_row.to_dict()['case_entry'],
        answers=session_row.to_dict()['answers'],
    ) if pack else None
    return jsonify({
        'success': True,
        'triage': session_row.to_dict(),
        'evaluation': evaluation,
    })


@triage_api.route('/intakes/<int:intake_id>/triage', methods=['PUT', 'POST'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def save_intake_triage(intake_id):
    data = request.get_json(silent=True) or {}
    try:
        session_row, evaluation = triage.save_intake_triage(
            intake_id, data, actor=current_user)
    except service.CoreError as exc:
        db.session.rollback()
        return _err(exc)
    commit_err = _commit()
    if commit_err:
        return commit_err
    intake = db.session.get(Intake, intake_id)
    return jsonify({
        'success': True,
        'triage': session_row.to_dict(),
        'evaluation': evaluation,
        'intake': intake.to_dict() if intake else None,
    })


@triage_api.route('/incidents/<int:incident_id>/triage', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def get_incident_triage(incident_id):
    incident = db.session.get(Incident, incident_id)
    if incident is None:
        return jsonify({'success': False, 'message': 'Incident not found'}), 404
    rows = (IntakeTriageSession.query
            .filter_by(incident_id=incident.id)
            .order_by(IntakeTriageSession.updated_at.desc())
            .all())
    return jsonify({'success': True, 'triage_sessions': [r.to_dict() for r in rows]})


@triage_api.route('/case-types', methods=['GET'])
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def search_case_types():
    """Search bundled MPDS v5 case types by code (e.g. 1A1) or event type.

    Free-text case types are always supported without selecting from this list.
    """
    from core.mpds_dataset import search_case_types as _search
    q = request.args.get('q', '')
    try:
        limit = int(request.args.get('limit', 25))
    except (TypeError, ValueError):
        limit = 25
    items = _search(query=q, limit=limit)
    return jsonify({
        'success': True,
        'query': q,
        'supports_free_text': True,
        'case_types': items,
    })


@triage_api.route('/incidents', methods=['POST'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def create_standalone_incident():
    """Create a CAD Main incident directly without pre-defined lists or intakes."""
    data = request.get_json(silent=True) or {}
    location = (data.get('location') or data.get('location_text') or '').strip()
    problem = (data.get('description') or data.get('problem_text')
               or data.get('case_type') or '').strip()
    ampds_code = (data.get('ampds_code') or '').strip().upper()[:20] or None
    if not location and not problem and not ampds_code:
        return jsonify({
            'success': False,
            'message': 'Provide at least a location, case type, or description',
        }), 400
    priority_code = (data.get('priority_code') or '').strip().upper() or None
    if not priority_code and ampds_code:
        from core.mpds_dataset import derive_priority
        priority_code = derive_priority(ampds_code, problem)
    intake_payload = {
        'source': data.get('source') or 'dispatch',
        'location_text': location or 'Location pending',
        'caller_name': (data.get('caller') or data.get('caller_name') or '').strip() or None,
        'callback_number': (data.get('callback_number') or '').strip() or None,
        'problem_text': problem or ampds_code or 'Incident',
        'operator_summary': problem or ampds_code or 'Incident',
        'priority_code': priority_code or 'P3',
        'ampds_code': ampds_code,
    }
    try:
        intake = service.create_intake(intake_payload, actor=current_user)
        intake, incident = service.route_intake(intake.id, target='MAIN', actor=current_user)
    except service.CoreError as exc:
        db.session.rollback()
        return _err(exc)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({
        'success': True,
        'incident': incident.to_dict(),
        'intake': intake.to_dict(),
    }), 201


@triage_api.route('/units', methods=['POST'])
@login_required
@permission_required(Permission.CREATE_INCIDENT)
def create_standalone_unit():
    """Add an ad-hoc unit directly from Dispatch without pre-defined unit lists."""
    from models import Unit, UnitType
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or data.get('callsign') or '').strip()[:64]
    if not name:
        return jsonify({'success': False, 'message': 'Unit name/callsign is required'}), 400
    existing = Unit.query.filter(db.func.lower(Unit.name) == name.lower()).first()
    if existing is not None:
        return jsonify({'success': False, 'message': f"Unit '{name}' already exists"}), 409

    type_name = (data.get('type') or data.get('unit_type') or 'General').strip()[:50] or 'General'
    unit_type = UnitType.query.filter(db.func.lower(UnitType.name) == type_name.lower()).first()
    if unit_type is None:
        unit_type = UnitType(name=type_name, description=f'{type_name} unit')
        db.session.add(unit_type)
        db.session.flush()

    unit = Unit(
        name=name,
        type_id=unit_type.id,
        location=(data.get('location') or '').strip()[:200] or None,
        status='available',
        active=True,
    )
    db.session.add(unit)
    commit_err = _commit()
    if commit_err:
        return commit_err
    return jsonify({
        'success': True,
        'unit': {
            'id': unit.id,
            'name': unit.name,
            'status': unit.status,
            'type': unit_type.name,
            'location': unit.location,
        },
    }), 201
