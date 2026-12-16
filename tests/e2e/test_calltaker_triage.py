"""Call Taker structured questioning & triage engine (Medical, Fire, Police/Security)."""
from core import service, triage
from core.chronology import ChronologyAction as CA
from core.models import ChronologyEntry, Intake, TriageProtocolPack
from extensions import db
from models import Incident


def _login(app):
    client = app.test_client()
    client.post('/auth/login', data={'username': 'admin', 'password': 'admin'},
                follow_redirects=True)
    return client


def test_starter_packs_seeded_for_all_three_disciplines(app):
    client = _login(app)
    res = client.get('/api/core/triage/packs')
    assert res.status_code == 200
    data = res.get_json()
    assert data['success'] is True
    by_disc = {p['discipline']: p for p in data['packs']}
    assert set(by_disc.keys()) == {'medical', 'fire', 'police'}
    assert by_disc['medical']['code'] == 'MED-STARTER'
    assert by_disc['fire']['code'] == 'FIRE-STARTER'
    assert by_disc['police']['code'] == 'POL-STARTER'
    assert len(by_disc['medical']['definition']['complaints']) >= 7
    assert len(by_disc['fire']['definition']['complaints']) >= 5
    assert len(by_disc['police']['definition']['complaints']) >= 5


def test_medical_evaluation_and_early_send(app):
    client = _login(app)
    res = client.post('/api/core/triage/evaluate', json={
        'discipline': 'medical',
        'complaint_code': 'MED-CP',
        'case_entry': {'conscious': 'yes', 'breathing': 'difficult', 'patient_age': '62M'},
        'answers': {'clammy_sob': 'yes', 'radiating': 'yes'},
    })
    assert res.status_code == 200
    ev = res.get_json()['evaluation']
    assert ev['early_send_triggered'] is True
    assert ev['suggested_priority'] == 'P1'
    assert ev['determinant_code'] == 'MED-CP-P1'
    assert any('clammy' in r.lower() for r in ev['early_send_reasons'])
    assert len(ev['pdis']) >= 2


def test_fire_evaluation_hazards_and_multi_agency(app):
    client = _login(app)
    res = client.post('/api/core/triage/evaluate', json={
        'discipline': 'fire',
        'complaint_code': 'FIRE-VEH',
        'case_entry': {'trapped_or_injured': 'trapped', 'flames_or_smoke': 'flames',
                       'site_hazards': 'LPG cylinder in boot'},
        'answers': {'occupants_out': 'no', 'fuel_type': 'ev_hybrid'},
    })
    assert res.status_code == 200
    ev = res.get_json()['evaluation']
    assert ev['early_send_triggered'] is True
    assert ev['suggested_priority'] == 'P1'
    assert 'medical' in ev['multi_agency']
    assert any('EV/Hybrid' in h for h in ev['hazards'])
    assert any('LPG cylinder' in h for h in ev['hazards'])


def test_police_evaluation_weapon_and_suspicious_item(app):
    client = _login(app)
    res = client.post('/api/core/triage/evaluate', json={
        'discipline': 'police',
        'complaint_code': 'POL-SUSP',
        'case_entry': {'weapon_or_threat': 'no', 'suspect_present': 'unknown',
                       'medical_needed': 'no'},
        'answers': {'unattended_item': 'item', 'threat_indicators': 'yes'},
    })
    assert res.status_code == 200
    ev = res.get_json()['evaluation']
    assert ev['early_send_triggered'] is True
    assert ev['suggested_priority'] == 'P1'
    assert ev['determinant_code'] == 'POL-SUSP-P1'
    assert any('Unattended' in h for h in ev['hazards'])


def test_early_send_route_then_continue_kqs_and_pdis_to_incident_chronology(app):
    client = _login(app)

    # 1. Create open intake
    r_in = client.post('/api/core/intakes', json={
        'source': 'telephone',
        'caller_name': 'Sam Caller',
        'callback_number': '0411222333',
        'location_text': '120 St Georges Tce, Perth',
        'problem_text': 'Collapsed male',
    })
    assert r_in.status_code == 201
    intake_id = r_in.get_json()['intake']['id']

    # 2. Case Entry triggers Early Send (not breathing)
    r_t1 = client.put(f'/api/core/intakes/{intake_id}/triage', json={
        'discipline': 'medical',
        'complaint_code': 'MED-CA',
        'case_entry': {'conscious': 'no', 'breathing': 'no'},
    })
    assert r_t1.status_code == 200
    d1 = r_t1.get_json()
    assert d1['triage']['early_send_triggered'] is True
    assert d1['triage']['suggested_priority'] == 'P1'
    assert d1['intake']['priority_code'] == 'P1'

    # 3. Early Send routes intake to CAD Main immediately
    r_rt = client.post(f'/api/core/intakes/{intake_id}/route', json={'target': 'MAIN'})
    assert r_rt.status_code == 201
    incident_id = r_rt.get_json()['incident']['id']

    # 4. Call Taker stays on line, answers KQs & ticks PDIs AFTER routing
    r_t2 = client.put(f'/api/core/intakes/{intake_id}/triage', json={
        'expected_version': d1['triage']['row_version'],
        'answers': {'flat_surface': 'yes', 'aed_available': 'yes', 'cpr_started': 'yes'},
        'pdi_acknowledged': ['ca_cpr', 'ca_aed'],
        'status': 'COMPLETED',
    })
    assert r_t2.status_code == 200
    d2 = r_t2.get_json()
    assert d2['triage']['incident_id'] == incident_id
    assert d2['triage']['status'] == 'COMPLETED'
    assert set(d2['triage']['pdi_acknowledged']) == {'ca_cpr', 'ca_aed'}

    # 5. Incident endpoint exposes the linked triage session
    r_inc_t = client.get(f'/api/core/incidents/{incident_id}/triage')
    assert r_inc_t.status_code == 200
    sessions = r_inc_t.get_json()['triage_sessions']
    assert len(sessions) == 1
    assert sessions[0]['determinant_code'] == 'MED-CA-P1'

    # 6. Chronology on the routed incident has PDI & triage updates
    with app.app_context():
        actions = [e.action_type for e in ChronologyEntry.query.filter_by(
            incident_id=incident_id).all()]
        assert CA.TRIAGE_PDI_GIVEN in actions
        assert CA.TRIAGE_UPDATED in actions
        intake_actions = [e.action_type for e in ChronologyEntry.query.filter_by(
            intake_id=intake_id).all()]
        assert CA.TRIAGE_EARLY_SEND in intake_actions


def test_post_route_priority_upgrade_from_triage(app):
    client = _login(app)
    r_in = client.post('/api/core/intakes', json={
        'source': 'telephone',
        'location_text': '10 Hay St',
        'problem_text': 'Fall at venue',
        'priority_code': 'P3',
    })
    intake_id = r_in.get_json()['intake']['id']
    r_rt = client.post(f'/api/core/intakes/{intake_id}/route', json={'target': 'MAIN'})
    incident_id = r_rt.get_json()['incident']['id']

    # Call Taker continues questioning and discovers unconsciousness -> upgrades incident to P1
    r_t = client.put(f'/api/core/intakes/{intake_id}/triage', json={
        'discipline': 'medical',
        'complaint_code': 'MED-FL',
        'case_entry': {'conscious': 'no'},
    })
    assert r_t.status_code == 200
    with app.app_context():
        inc = db.session.get(Incident, incident_id)
        assert inc.priority == Incident.PRIORITY_CRITICAL


def test_custom_pack_import_validation_and_activation(app):
    client = _login(app)

    # Invalid pack (missing complaints) -> 400
    bad = client.post('/api/core/triage/packs', json={
        'code': 'MED-BAD',
        'discipline': 'medical',
        'name': 'Bad Pack',
        'definition': {'case_entry': [{'id': 'q1', 'prompt': 'Q?'}], 'complaints': []},
    })
    assert bad.status_code == 400

    # Valid custom pack staged then activated -> retires previous active pack in discipline
    good_def = {
        'discipline_label': 'Custom Medical',
        'case_entry': [
            {'id': 'awake', 'prompt': 'Awake?', 'type': 'choice',
             'options': [{'value': 'yes', 'label': 'Yes'}, {'value': 'no', 'label': 'No'}],
             'early_send_on': ['no']},
        ],
        'complaints': [
            {'code': 'CM-1', 'title': 'Custom Card', 'default_priority': 'P2',
             'questions': [{'id': 'q1', 'prompt': 'Severe?', 'type': 'choice',
                            'options': [{'value': 'yes', 'label': 'Yes'}],
                            'priority_on': {'yes': 'P1'}}],
             'pdis': [{'id': 'p1', 'text': 'Stay calm', 'critical': False}]},
        ],
    }
    r_imp = client.post('/api/core/triage/packs', json={
        'code': 'MED-CUSTOM',
        'discipline': 'medical',
        'name': 'Custom Medical v1',
        'definition': good_def,
        'activate': False,
    })
    assert r_imp.status_code == 201
    pack_id = r_imp.get_json()['pack']['id']
    assert r_imp.get_json()['pack']['status'] == 'STAGED'

    r_act = client.post(f'/api/core/triage/packs/{pack_id}/activate')
    assert r_act.status_code == 200
    assert r_act.get_json()['pack']['status'] == 'ACTIVE'

    with app.app_context():
        starter = TriageProtocolPack.query.filter_by(code='MED-STARTER').first()
        assert starter.status == TriageProtocolPack.STATUS_RETIRED
        # Restore starter active so other tests in shared DB see starter
        triage.activate_pack(starter.id)
        db.session.commit()


def test_triage_optimistic_concurrency_and_closed_intake(app):
    client = _login(app)
    r_in = client.post('/api/core/intakes', json={'location_text': '1 Murray St'})
    intake_id = r_in.get_json()['intake']['id']

    r1 = client.put(f'/api/core/intakes/{intake_id}/triage', json={
        'discipline': 'fire',
        'complaint_code': 'FIRE-AFA',
    })
    assert r1.status_code == 200
    v1 = r1.get_json()['triage']['row_version']

    r2 = client.put(f'/api/core/intakes/{intake_id}/triage', json={
        'expected_version': v1 + 99,
        'answers': {'confirmed_fire': 'yes'},
    })
    assert r2.status_code == 409

    # Close intake -> further triage updates rejected with 409
    r_close = client.post(f'/api/core/intakes/{intake_id}/close',
                          json={'state': Intake.STATE_CANCELLED})
    assert r_close.status_code == 200
    r3 = client.put(f'/api/core/intakes/{intake_id}/triage', json={
        'answers': {'confirmed_fire': 'no'},
    })
    assert r3.status_code == 409


def test_call_taker_page_renders_triage_ui(app):
    client = _login(app)
    res = client.get('/call-taker')
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert 'data-discipline="medical"' in html
    assert 'data-discipline="fire"' in html
    assert 'data-discipline="police"' in html
    assert 'Early Send' in html
    assert 'table-responsive' in html
    assert 'caseTypeSearch' in html


def test_mpds_v5_dataset_seeded_and_searchable_by_code_or_event_type(app):
    from models import AMPDSProtocol
    with app.app_context():
        assert AMPDSProtocol.query.count() >= 483
        p_1a1 = AMPDSProtocol.query.filter_by(unique_id='1A1').first()
        assert p_1a1 is not None
        assert 'Abdominal Pain' in p_1a1.subcategory

    client = _login(app)

    # Search by exact MPDS code (e.g. 1A1)
    r_code = client.get('/api/core/case-types?q=1A1')
    assert r_code.status_code == 200
    body = r_code.get_json()
    assert body['supports_free_text'] is True
    assert body['case_types'][0]['code'] == '1A1'
    assert 'Abdominal Pain' in body['case_types'][0]['description']
    assert body['case_types'][0]['priority'] == 'P3'

    # Search by event type text (e.g. Snakebite)
    r_text = client.get('/api/core/case-types?q=snakebite')
    assert r_text.status_code == 200
    items = r_text.get_json()['case_types']
    assert any(it['code'] == '2D4' and it['priority'] == 'P1' for it in items)

    # Search by non-numeric prefix code (e.g. 0D0 / Duress)
    r_duress = client.get('/api/core/case-types?q=duress')
    assert r_duress.status_code == 200
    codes = {it['code'] for it in r_duress.get_json()['case_types']}
    assert {'0D0', '0D1'} <= codes


def test_zero_config_free_text_and_mpds_standalone_workflow(app):
    """Call Taker and CAD Main run without any external APIs or pre-defined lists."""
    client = _login(app)

    # 1. Call Taker intake with MPDS code carries ampds_code to routed Incident
    r_in = client.post('/api/core/intakes', json={
        'location_text': 'Gate 4 North',
        'problem_text': '1A1 — Abdominal Pain/Problems: Abdominal Pain',
        'ampds_code': '1A1',
        'priority_code': 'P3',
    })
    assert r_in.status_code == 201
    intake = r_in.get_json()['intake']
    assert intake['ampds_code'] == '1A1'

    r_rt = client.post(f"/api/core/intakes/{intake['id']}/route",
                       json={'target': 'MAIN'})
    assert r_rt.status_code == 201
    inc = r_rt.get_json()['incident']
    assert inc['ampds_code'] == '1A1'

    # 2. CAD Main standalone free-text incident + ad-hoc unit (no pre-defined lists)
    r_free = client.post('/api/core/incidents', json={
        'location': 'Carpark B',
        'description': 'Visitor twisted ankle near exit',
        'priority_code': 'P4',
    })
    assert r_free.status_code == 201
    free_inc = r_free.get_json()['incident']
    assert free_inc['ampds_code'] is None
    assert 'twisted ankle' in (free_inc['description'] or '')

    r_unit = client.post('/api/core/units', json={
        'name': 'FIRSTAID-1',
        'type': 'First Aid',
        'location': 'Tent A',
    })
    assert r_unit.status_code == 201
    unit = r_unit.get_json()['unit']
    assert unit['name'] == 'FIRSTAID-1'

    # Assign the ad-hoc unit to the standalone free-text incident
    r_assign = client.post(f"/api/core/incidents/{free_inc['id']}/responses", json={
        'unit_id': unit['id'],
        'role': 'primary',
    })
    assert r_assign.status_code == 201

    # 3. CAD Main page renders quick incident + add unit controls
    r_main = client.get('/cad-main')
    assert r_main.status_code == 200
    main_html = r_main.get_data(as_text=True)
    assert 'toggleQuickInc()' in main_html
    assert 'toggleQuickUnit()' in main_html
    assert 'qIncCase' in main_html


def test_event_cad_empty_pack_rule_does_not_shadow_populated_rule(app):
    """Activating a location pack with no responders must not shadow a populated rule."""
    from core import service
    from core.models import EventResponseRule
    from extensions import db

    with app.app_context():
        ws = service.create_event_workspace({
            'code': 'EVT-NOSHADOW',
            'name': 'No-Shadow Event',
        })
        csv_text = 'location_name,map_reference,response_area\nMain Stage,GRID-A1,Sector North\n'
        pack, _ = service.stage_location_pack(ws.id, csv_text)
        service.activate_location_pack(pack.id)
        db.session.commit()

        # No empty rule should have been auto-created
        assert EventResponseRule.query.filter_by(
            event_workspace_id=ws.id, map_reference='GRID-A1').count() == 0

        # Even if a legacy empty rule exists alongside a populated rule, the populated rule wins
        db.session.add(EventResponseRule(
            event_workspace_id=ws.id, pack_id=pack.id,
            map_reference='GRID-A1', response_area='Sector North',
            primary_responder=None, secondary_responder=None,
        ))
        db.session.add(EventResponseRule(
            event_workspace_id=ws.id, pack_id=None,
            map_reference='GRID-A1', response_area='Sector North',
            primary_responder='MEDIC-1', secondary_responder='MEDIC-2',
        ))
        db.session.commit()

        resolved = service.resolve_event_response(ws.id, map_reference='GRID-A1')
        assert resolved['primary_responder'] == 'MEDIC-1'
        assert resolved['secondary_responder'] == 'MEDIC-2'


def test_cad_reports_closed_status_plus_text_search_matches_csv(app):
    """Combining lifecycle_status=CLOSED with q text search returns identical rows in JSON and CSV."""
    client = _login(app)

    r_open = client.post('/api/core/incidents', json={
        'location': 'Harbour Pier 9',
        'description': 'Harbour filter parity check',
        'priority': 'P2',
    })
    assert r_open.status_code == 201
    open_id = r_open.get_json()['incident']['id']

    r_closed = client.post('/api/core/incidents', json={
        'location': 'Harbour Pier 10',
        'description': 'Harbour filter parity check',
        'priority': 'P2',
    })
    assert r_closed.status_code == 201
    closed_id = r_closed.get_json()['incident']['id']

    r_close = client.post(f'/api/core/incidents/{closed_id}/close', json={
        'outcome': 'Resolved',
    })
    assert r_close.status_code == 200

    qs = 'lifecycle_status=CLOSED&q=Harbour'
    r_list = client.get('/api/core/incidents?' + qs)
    assert r_list.status_code == 200
    list_ids = [i['id'] for i in r_list.get_json()['incidents']]
    assert closed_id in list_ids
    assert open_id not in list_ids

    r_search = client.get('/api/core/incidents/search?' + qs)
    assert r_search.status_code == 200
    search_ids = [i['id'] for i in r_search.get_json()['incidents']]
    assert search_ids == list_ids

    r_csv = client.get('/api/core/incidents.csv?' + qs)
    assert r_csv.status_code == 200
    csv_text = r_csv.get_data(as_text=True)
    assert 'Harbour Pier 10' in csv_text
    assert 'Harbour Pier 9' not in csv_text
