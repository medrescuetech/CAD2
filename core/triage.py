"""Configurable multi-discipline Call Taker questioning & triage engine.

Implements a 5-stage call-taking workflow (Case Entry -> Chief Complaint ->
Key Questions -> Early Send -> Determinant/Priority & Post-Dispatch Instructions)
backed by versioned `TriageProtocolPack` definitions and persisted per-intake
in `IntakeTriageSession`, with every update written to the append-only
chronology spine.
"""
import json
import uuid
from datetime import datetime

from extensions import db
from models import Incident
from core import chronology
from core.chronology import ChronologyAction as CA
from core.models import (Applications, ChronologyEntry, Intake,
                         IntakeTriageSession, TriageProtocolPack)
from core.triage_packs import STARTER_PACKS

# Higher rank = more urgent.
PRIORITY_ORDER = {'P1': 4, 'P2': 3, 'P3': 2, 'P4': 1, 'NONURGENT': 1}
PRIORITY_TO_INCIDENT_RANK = {
    'P1': Incident.PRIORITY_CRITICAL,
    'P2': Incident.PRIORITY_HIGH,
    'P3': Incident.PRIORITY_MEDIUM,
    'P4': Incident.PRIORITY_LOW,
    'NONURGENT': Incident.PRIORITY_LOW,
}


def _actor_id(actor):
    if actor is None:
        return None
    return actor if isinstance(actor, int) else getattr(actor, 'id', None)


def _more_urgent(a, b):
    """Return the higher-urgency priority code between a and b."""
    if not a:
        return b
    if not b:
        return a
    ra = PRIORITY_ORDER.get(str(a).upper(), 0)
    rb = PRIORITY_ORDER.get(str(b).upper(), 0)
    return a if ra >= rb else b


def validate_pack_definition(definition):
    """Validate a protocol pack JSON definition; raise ValueError if invalid."""
    if not isinstance(definition, dict):
        raise ValueError('Pack definition must be a JSON object')
    case_entry = definition.get('case_entry')
    complaints = definition.get('complaints')
    if not isinstance(case_entry, list) or not case_entry:
        raise ValueError('Pack definition requires a non-empty case_entry list')
    if not isinstance(complaints, list) or not complaints:
        raise ValueError('Pack definition requires a non-empty complaints list')
    seen_entry_ids = set()
    for q in case_entry:
        if not isinstance(q, dict) or not q.get('id') or not q.get('prompt'):
            raise ValueError('Each case_entry item must have id and prompt')
        if q['id'] in seen_entry_ids:
            raise ValueError(f"Duplicate case_entry id: {q['id']}")
        seen_entry_ids.add(q['id'])
    seen_codes = set()
    for c in complaints:
        if not isinstance(c, dict) or not c.get('code') or not c.get('title'):
            raise ValueError('Each complaint must have code and title')
        if c['code'] in seen_codes:
            raise ValueError(f"Duplicate complaint code: {c['code']}")
        seen_codes.add(c['code'])
        questions = c.get('questions', [])
        if not isinstance(questions, list):
            raise ValueError(f"Complaint {c['code']} questions must be a list")
        seen_qids = set()
        for q in questions:
            if not isinstance(q, dict) or not q.get('id') or not q.get('prompt'):
                raise ValueError(
                    f"Questions in {c['code']} must have id and prompt")
            if q['id'] in seen_qids:
                raise ValueError(
                    f"Duplicate question id '{q['id']}' in {c['code']}")
            seen_qids.add(q['id'])
    return True


def ensure_default_packs(session=None):
    """Seed active v1 starter packs for medical, fire, and police. Idempotent."""
    sess = session or db.session
    created = 0
    for spec in STARTER_PACKS:
        existing = (sess.query(TriageProtocolPack)
                    .filter_by(code=spec['code'])
                    .first())
        if existing is not None:
            continue
        pack = TriageProtocolPack(
            code=spec['code'],
            discipline=spec['discipline'],
            name=spec['name'],
            version=1,
            status=TriageProtocolPack.STATUS_ACTIVE,
            definition_json=json.dumps(spec['definition']),
            activated_at=datetime.utcnow(),
        )
        sess.add(pack)
        created += 1
    if created:
        sess.flush()
    return created


def list_packs(discipline=None, active_only=True, session=None):
    sess = session or db.session
    query = sess.query(TriageProtocolPack)
    if discipline:
        query = query.filter_by(discipline=discipline.strip().lower())
    if active_only:
        query = query.filter_by(status=TriageProtocolPack.STATUS_ACTIVE)
    return query.order_by(TriageProtocolPack.discipline,
                          TriageProtocolPack.code,
                          TriageProtocolPack.version.desc()).all()


def get_active_pack(discipline, session=None):
    sess = session or db.session
    return (sess.query(TriageProtocolPack)
            .filter_by(discipline=discipline.strip().lower(),
                       status=TriageProtocolPack.STATUS_ACTIVE)
            .order_by(TriageProtocolPack.version.desc())
            .first())


def import_pack(data, actor=None, activate=False, session=None):
    """Stage (and optionally activate) a versioned triage protocol pack."""
    from core.service import CoreError
    sess = session or db.session
    code = (data.get('code') or '').strip()
    discipline = (data.get('discipline') or '').strip().lower()
    name = (data.get('name') or '').strip()
    definition = data.get('definition')
    if not code or not name:
        raise CoreError('code and name are required')
    if discipline not in TriageProtocolPack.DISCIPLINES:
        raise CoreError(
            f"discipline must be one of: {', '.join(TriageProtocolPack.DISCIPLINES)}")
    try:
        validate_pack_definition(definition)
    except ValueError as exc:
        raise CoreError(str(exc))

    latest = (sess.query(TriageProtocolPack)
              .filter_by(code=code)
              .order_by(TriageProtocolPack.version.desc())
              .first())
    pack = TriageProtocolPack(
        code=code,
        discipline=discipline,
        name=name,
        version=(latest.version + 1) if latest else 1,
        status=TriageProtocolPack.STATUS_STAGED,
        definition_json=json.dumps(definition),
        created_by_id=_actor_id(actor),
    )
    sess.add(pack)
    sess.flush()
    if activate:
        activate_pack(pack.id, actor=actor, session=sess)
    return pack


def activate_pack(pack_id, actor=None, session=None):
    """Activate a staged triage protocol pack and retire prior active pack(s) in its discipline."""
    from core.service import NotFoundError
    sess = session or db.session
    pack = sess.get(TriageProtocolPack, pack_id)
    if pack is None:
        raise NotFoundError('Triage protocol pack')
    prior = (sess.query(TriageProtocolPack)
             .filter(TriageProtocolPack.discipline == pack.discipline,
                     TriageProtocolPack.status == TriageProtocolPack.STATUS_ACTIVE,
                     TriageProtocolPack.id != pack.id)
             .all())
    for p in prior:
        p.status = TriageProtocolPack.STATUS_RETIRED
    pack.status = TriageProtocolPack.STATUS_ACTIVE
    pack.activated_at = datetime.utcnow()
    chronology.record(
        CA.TRIAGE_PACK_ACTIVATED,
        entity_type='triage_protocol_pack',
        entity_id=pack.id,
        actor_id=_actor_id(actor),
        actor_is_system=actor is None,
        source_application=Applications.CALL_TAKER,
        summary=f"Triage pack '{pack.code}' v{pack.version} ({pack.discipline}) activated",
        payload={'code': pack.code, 'discipline': pack.discipline, 'version': pack.version},
        session=sess,
    )
    return pack


def _option_label(question, value):
    for opt in question.get('options') or []:
        if str(opt.get('value')) == str(value):
            return opt.get('label', str(value))
    return str(value)


def _is_visible(question, answers):
    cond = question.get('show_if')
    if not cond or not isinstance(cond, dict):
        return True
    for qid, expected in cond.items():
        actual = answers.get(qid)
        if isinstance(expected, list):
            if actual not in expected:
                return False
        elif actual != expected:
            return False
    return True


def evaluate_triage(definition, complaint_code=None, case_entry=None, answers=None):
    """Evaluate Case Entry + Chief Complaint + Key Questions deterministically.

    Returns a dict with suggested priority, determinant code/label, early-send
    status/reasons, hazards, multi-agency flags, PDIs, exit prompts, and
    human-readable Q&A summary lines.
    """
    case_entry = case_entry or {}
    answers = answers or {}
    early_send_reasons = []
    hazards = []
    multi_agency = []
    suggested_priority = None
    summary_lines = []

    # 1. Evaluate Case Entry
    for q in definition.get('case_entry') or []:
        qid = q['id']
        val = case_entry.get(qid)
        if val in (None, ''):
            continue
        label = _option_label(q, val)
        summary_lines.append(f"Case Entry — {q['prompt']} {label}")
        if qid == 'site_hazards' and str(val).strip():
            hazards.append(str(val).strip())
        if val in (q.get('early_send_on') or []):
            reason = q.get('early_send_reason') or f"{q['prompt']} ({label})"
            if reason not in early_send_reasons:
                early_send_reasons.append(reason)
            suggested_priority = _more_urgent(suggested_priority, 'P1')
        prio = (q.get('priority_on') or {}).get(val)
        if prio:
            suggested_priority = _more_urgent(suggested_priority, prio)
        haz = (q.get('hazard_on') or {}).get(val)
        if haz and haz not in hazards:
            hazards.append(haz)
        ma = (q.get('multi_agency_on') or {}).get(val)
        if ma and ma not in multi_agency:
            multi_agency.append(ma)

    # 2. Match Chief Complaint
    complaint = None
    if complaint_code:
        for c in definition.get('complaints') or []:
            if c.get('code') == complaint_code:
                complaint = c
                break

    pdis = []
    exit_prompts = []
    complaint_title = None
    if complaint:
        complaint_title = complaint['title']
        if complaint.get('default_priority'):
            suggested_priority = _more_urgent(
                suggested_priority, complaint['default_priority'])
        if complaint.get('early_send'):
            reason = complaint.get('early_send_reason') or complaint['title']
            if reason not in early_send_reasons:
                early_send_reasons.append(reason)
            suggested_priority = _more_urgent(suggested_priority, 'P1')

        # 3. Evaluate Key Questions
        for q in complaint.get('questions') or []:
            if not _is_visible(q, answers):
                continue
            qid = q['id']
            val = answers.get(qid)
            if val in (None, ''):
                continue
            label = _option_label(q, val)
            summary_lines.append(f"KQ — {q['prompt']} {label}")
            if val in (q.get('early_send_on') or []):
                reason = q.get('early_send_reason') or f"{q['prompt']} ({label})"
                if reason not in early_send_reasons:
                    early_send_reasons.append(reason)
                suggested_priority = _more_urgent(suggested_priority, 'P1')
            prio = (q.get('priority_on') or {}).get(val)
            if prio:
                suggested_priority = _more_urgent(suggested_priority, prio)
            haz = (q.get('hazard_on') or {}).get(val)
            if haz and haz not in hazards:
                hazards.append(haz)
            ma = (q.get('multi_agency_on') or {}).get(val)
            if ma and ma not in multi_agency:
                multi_agency.append(ma)

        pdis = list(complaint.get('pdis') or [])
        exit_prompts = list(complaint.get('exit_prompts') or [])

    if not suggested_priority:
        suggested_priority = 'P3'

    prefix = complaint_code or (definition.get('discipline_label', 'TRIAGE')[:3].upper() + '-ENTRY')
    determinant_code = f'{prefix}-{suggested_priority}'
    if complaint_title:
        determinant_label = f'{complaint_title} ({suggested_priority})'
    else:
        determinant_label = f"{definition.get('discipline_label', 'Triage')} Case Entry ({suggested_priority})"

    return {
        'complaint_code': complaint_code if complaint else None,
        'complaint_title': complaint_title,
        'early_send_triggered': bool(early_send_reasons),
        'early_send_reasons': early_send_reasons,
        'suggested_priority': suggested_priority,
        'determinant_code': determinant_code,
        'determinant_label': determinant_label,
        'hazards': hazards,
        'multi_agency': multi_agency,
        'pdis': pdis,
        'exit_prompts': exit_prompts,
        'summary_lines': summary_lines,
    }


def _merge_csv_text(existing, items):
    parts = [p.strip() for p in (existing or '').split(',') if p.strip()]
    for item in items:
        s = str(item).strip()
        if s and s not in parts:
            parts.append(s)
    return ', '.join(parts) if parts else existing


def save_intake_triage(intake_id, payload, actor=None, session=None):
    """Create or update the structured triage session for an intake.

    Works both before routing (OPEN) and after Early Send / routing (ROUTED),
    streaming updates into the linked incident's append-only chronology.
    """
    from core.service import ConflictError, CoreError, NotFoundError, priority_rank_for
    sess = session or db.session
    intake = sess.get(Intake, intake_id)
    if intake is None:
        raise NotFoundError('Intake')
    if intake.state not in (Intake.STATE_OPEN, Intake.STATE_ROUTED):
        raise ConflictError(f'Intake is {intake.state}; triage cannot be updated')

    triage = (sess.query(IntakeTriageSession)
              .filter_by(intake_id=intake.id)
              .first())
    expected_version = payload.get('expected_version')
    if triage is not None and expected_version is not None and triage.row_version != expected_version:
        raise ConflictError(
            f'Triage session was modified (version {triage.row_version}); refresh and retry')

    pack = None
    if payload.get('pack_id'):
        pack = sess.get(TriageProtocolPack, int(payload['pack_id']))
        if pack is None:
            raise NotFoundError('Triage protocol pack')
    elif payload.get('discipline'):
        pack = get_active_pack(payload['discipline'], session=sess)
        if pack is None:
            ensure_default_packs(session=sess)
            pack = get_active_pack(payload['discipline'], session=sess)
        if pack is None:
            raise CoreError(f"No active triage pack for discipline '{payload['discipline']}'")
    elif triage is not None:
        pack = sess.get(TriageProtocolPack, triage.pack_id)
    else:
        raise CoreError('discipline or pack_id is required')

    definition = pack.definition()
    case_entry = payload.get('case_entry')
    if case_entry is None:
        case_entry = json.loads(triage.case_entry_json) if (triage and triage.case_entry_json) else {}
    answers = payload.get('answers')
    if answers is None:
        answers = json.loads(triage.answers_json) if (triage and triage.answers_json) else {}
    complaint_code = payload.get('complaint_code')
    if complaint_code is None and triage is not None and triage.pack_id == pack.id:
        complaint_code = triage.complaint_code

    prior_pdis = set(json.loads(triage.pdi_ack_json)) if (triage and triage.pdi_ack_json) else set()
    if 'pdi_acknowledged' in payload and payload['pdi_acknowledged'] is not None:
        new_pdis = list(dict.fromkeys(str(p) for p in payload['pdi_acknowledged']))
    else:
        new_pdis = sorted(prior_pdis)
    newly_acked_pdis = [p for p in new_pdis if p not in prior_pdis]

    result = evaluate_triage(
        definition,
        complaint_code=complaint_code,
        case_entry=case_entry,
        answers=answers,
    )

    was_early_send = bool(triage.early_send_triggered) if triage else False
    if triage is None:
        triage = IntakeTriageSession(
            intake_id=intake.id,
            incident_id=intake.incident_id,
            pack_id=pack.id,
            discipline=pack.discipline,
            created_by_id=_actor_id(actor),
        )
        sess.add(triage)
    else:
        triage.pack_id = pack.id
        triage.discipline = pack.discipline
        triage.incident_id = intake.incident_id
        triage.row_version += 1

    triage.complaint_code = result['complaint_code']
    triage.complaint_title = result['complaint_title']
    triage.case_entry_json = json.dumps(case_entry)
    triage.answers_json = json.dumps(answers)
    triage.pdi_ack_json = json.dumps(new_pdis)
    triage.early_send_triggered = result['early_send_triggered']
    triage.early_send_reasons_json = json.dumps(result['early_send_reasons'])
    triage.suggested_priority = result['suggested_priority']
    triage.determinant_code = result['determinant_code']
    triage.determinant_label = result['determinant_label']
    triage.hazards_json = json.dumps(result['hazards'])
    triage.multi_agency_json = json.dumps(result['multi_agency'])
    if payload.get('status') in (IntakeTriageSession.STATUS_IN_PROGRESS,
                                 IntakeTriageSession.STATUS_COMPLETED):
        triage.status = payload['status']
    sess.flush()

    # Sync suggested priority / hazards / multi-agency onto Intake (and live Incident if routed)
    apply_priority = payload.get('apply_priority', True)
    if apply_priority and result['suggested_priority']:
        best = _more_urgent(intake.priority_code, result['suggested_priority'])
        if best != intake.priority_code:
            intake.priority_code = best
            intake.priority_rank = priority_rank_for(best)
    if result['hazards']:
        intake.hazards = _merge_csv_text(intake.hazards, result['hazards'])
    if result['multi_agency']:
        intake.other_agencies = _merge_csv_text(intake.other_agencies, result['multi_agency'])

    correlation = uuid.uuid4().hex
    incident = sess.get(Incident, intake.incident_id) if intake.incident_id else None
    if incident is not None and apply_priority and result['suggested_priority']:
        new_rank = PRIORITY_TO_INCIDENT_RANK.get(result['suggested_priority'])
        if new_rank and (incident.priority is None or new_rank > incident.priority):
            old_prio = incident.priority
            incident.priority = new_rank
            chronology.record(
                CA.PRIORITY_CHANGED,
                incident_id=incident.id,
                intake_id=intake.id,
                entity_type='incident',
                entity_id=incident.id,
                actor_id=_actor_id(actor),
                actor_is_system=actor is None,
                source_application=Applications.CALL_TAKER,
                correlation_id=correlation,
                summary=f"Priority upgraded to {result['suggested_priority']} from triage ({result['determinant_code']})",
                payload={'before': old_prio, 'after': new_rank,
                         'determinant_code': result['determinant_code']},
                session=sess,
            )

    if result['early_send_triggered'] and not was_early_send:
        chronology.record(
            CA.TRIAGE_EARLY_SEND,
            incident_id=intake.incident_id,
            intake_id=intake.id,
            entity_type='intake_triage_session',
            entity_id=triage.id,
            actor_id=_actor_id(actor),
            actor_is_system=actor is None,
            source_application=Applications.CALL_TAKER,
            correlation_id=correlation,
            severity=ChronologyEntry.SEVERITY_WARNING,
            summary=f"Early Send triggered ({result['determinant_code']}): "
                    + '; '.join(result['early_send_reasons']),
            payload={'determinant_code': result['determinant_code'],
                     'reasons': result['early_send_reasons'],
                     'suggested_priority': result['suggested_priority']},
            session=sess,
        )

    pdi_map = {p['id']: p['text'] for p in result['pdis']}
    for pid in newly_acked_pdis:
        chronology.record(
            CA.TRIAGE_PDI_GIVEN,
            incident_id=intake.incident_id,
            intake_id=intake.id,
            entity_type='intake_triage_session',
            entity_id=triage.id,
            actor_id=_actor_id(actor),
            actor_is_system=actor is None,
            source_application=Applications.CALL_TAKER,
            correlation_id=correlation,
            summary=f"PDI delivered: {pdi_map.get(pid, pid)}",
            payload={'pdi_id': pid, 'text': pdi_map.get(pid)},
            session=sess,
        )

    chronology.record(
        CA.TRIAGE_UPDATED,
        incident_id=intake.incident_id,
        intake_id=intake.id,
        entity_type='intake_triage_session',
        entity_id=triage.id,
        actor_id=_actor_id(actor),
        actor_is_system=actor is None,
        source_application=Applications.CALL_TAKER,
        correlation_id=correlation,
        summary=f"Triage [{result['determinant_code']}] {result['determinant_label']}",
        payload={
            'discipline': pack.discipline,
            'complaint_code': result['complaint_code'],
            'determinant_code': result['determinant_code'],
            'suggested_priority': result['suggested_priority'],
            'summary_lines': result['summary_lines'],
            'hazards': result['hazards'],
            'multi_agency': result['multi_agency'],
        },
        session=sess,
    )

    return triage, result


def attach_triage_to_incident(intake, incident, actor=None, session=None):
    """Link any existing IntakeTriageSession to the newly routed Incident."""
    sess = session or db.session
    triage = (sess.query(IntakeTriageSession)
              .filter_by(intake_id=intake.id)
              .first())
    if triage is None:
        return None
    triage.incident_id = incident.id
    chronology.record(
        CA.TRIAGE_UPDATED,
        incident_id=incident.id,
        intake_id=intake.id,
        entity_type='intake_triage_session',
        entity_id=triage.id,
        actor_id=_actor_id(actor),
        actor_is_system=actor is None,
        source_application=Applications.CALL_TAKER,
        summary=f"Triage linked on route: [{triage.determinant_code}] {triage.determinant_label}",
        payload={
            'determinant_code': triage.determinant_code,
            'suggested_priority': triage.suggested_priority,
            'early_send_triggered': bool(triage.early_send_triggered),
        },
        session=sess,
    )
    return triage
