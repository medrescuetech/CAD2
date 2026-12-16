"""Original, non-proprietary starter Call Taker questioning protocol packs.

Covers three operational disciplines:
  - medical (Ambulance / Medical)
  - fire (Fire & Rescue)
  - police (Police / Security)

Each pack follows a 5-stage call-taking structure:
  1. Case Entry (universal life-threat / scene-safety screening)
  2. Chief Complaint selection
  3. Key Questions (closed/binary & choice questions with conditional visibility)
  4. Early "Send" Points (immediate dispatch trigger on critical answers)
  5. Determinant/Priority suggestion + Post-Dispatch Instructions (PDIs) & Exit prompts

Agencies can stage and activate their own versioned JSON packs via the triage API.
"""

STARTER_PACKS = [
    {
        'code': 'MED-STARTER',
        'discipline': 'medical',
        'name': 'Medical / Ambulance Starter Protocol',
        'definition': {
            'discipline_label': 'Medical / Ambulance',
            'case_entry': [
                {
                    'id': 'conscious',
                    'prompt': 'Is the patient conscious (awake and responding)?',
                    'type': 'choice',
                    'options': [
                        {'value': 'yes', 'label': 'Yes'},
                        {'value': 'altered', 'label': 'Altered / drowsy / confused'},
                        {'value': 'no', 'label': 'No — unresponsive'},
                        {'value': 'unknown', 'label': 'Unknown'},
                    ],
                    'early_send_on': ['no'],
                    'early_send_reason': 'Patient unresponsive',
                    'priority_on': {'no': 'P1', 'altered': 'P2'},
                },
                {
                    'id': 'breathing',
                    'prompt': 'Is the patient breathing normally?',
                    'type': 'choice',
                    'options': [
                        {'value': 'yes', 'label': 'Yes — normal'},
                        {'value': 'difficult', 'label': 'Difficulty breathing'},
                        {'value': 'abnormal', 'label': 'Abnormal / gasping / agonal'},
                        {'value': 'no', 'label': 'No — not breathing'},
                        {'value': 'unknown', 'label': 'Unknown'},
                    ],
                    'early_send_on': ['no', 'abnormal'],
                    'early_send_reason': 'Not breathing or abnormal/agonal breathing',
                    'priority_on': {'no': 'P1', 'abnormal': 'P1', 'difficult': 'P2'},
                },
                {
                    'id': 'severe_bleeding',
                    'prompt': 'Is there severe or uncontrolled bleeding?',
                    'type': 'choice',
                    'options': [
                        {'value': 'no', 'label': 'No'},
                        {'value': 'yes', 'label': 'Yes — severe / spurting / pooling'},
                    ],
                    'early_send_on': ['yes'],
                    'early_send_reason': 'Severe uncontrolled bleeding',
                    'priority_on': {'yes': 'P1'},
                },
                {
                    'id': 'patient_age',
                    'prompt': 'Approximate patient age (years, or note infant/child)',
                    'type': 'text',
                    'placeholder': 'e.g. 64M, 4yo child, infant',
                },
            ],
            'complaints': [
                {
                    'code': 'MED-CA',
                    'title': 'Cardiac Arrest / Not Breathing',
                    'keywords': ['arrest', 'cpr', 'not breathing', 'no pulse', 'collapsed', 'agonal'],
                    'default_priority': 'P1',
                    'early_send': True,
                    'early_send_reason': 'Suspected cardiac arrest',
                    'questions': [
                        {
                            'id': 'flat_surface',
                            'prompt': 'Is the patient flat on their back on a firm surface?',
                            'type': 'choice',
                            'options': [
                                {'value': 'yes', 'label': 'Yes'},
                                {'value': 'no', 'label': 'No — on bed/chair/confined'},
                            ],
                        },
                        {
                            'id': 'aed_available',
                            'prompt': 'Is a defibrillator (AED) available nearby?',
                            'type': 'choice',
                            'options': [
                                {'value': 'yes', 'label': 'Yes — sending someone to get it'},
                                {'value': 'no', 'label': 'No'},
                                {'value': 'unknown', 'label': 'Unknown'},
                            ],
                        },
                        {
                            'id': 'cpr_started',
                            'prompt': 'Have chest compressions been started?',
                            'type': 'choice',
                            'options': [
                                {'value': 'yes', 'label': 'Yes — in progress'},
                                {'value': 'no', 'label': 'No — guiding caller now'},
                            ],
                        },
                    ],
                    'pdis': [
                        {'id': 'ca_cpr', 'category': 'care', 'critical': True,
                         'text': 'Begin firm, fast chest compressions in the centre of the chest (100–120/min).'},
                        {'id': 'ca_aed', 'category': 'care', 'critical': True,
                         'text': 'Send a bystander to fetch the nearest AED and apply pads as soon as it arrives.'},
                        {'id': 'ca_access', 'category': 'access', 'critical': False,
                         'text': 'Unlock entrance doors, turn on outside lights, and send someone to flag down crews if available.'},
                    ],
                    'exit_prompts': [
                        'Stay on the line until crews arrive and take over compressions.',
                    ],
                },
                {
                    'code': 'MED-BR',
                    'title': 'Breathing Difficulty',
                    'keywords': ['asthma', 'short of breath', 'sob', 'wheezing', 'choking', 'anaphylaxis'],
                    'default_priority': 'P2',
                    'questions': [
                        {
                            'id': 'speak_sentences',
                            'prompt': 'Can the patient speak in full sentences?',
                            'type': 'choice',
                            'options': [
                                {'value': 'yes', 'label': 'Yes'},
                                {'value': 'short_phrases', 'label': 'Only short words / gasping'},
                                {'value': 'no', 'label': 'Unable to speak'},
                            ],
                            'early_send_on': ['no', 'short_phrases'],
                            'early_send_reason': 'Severe respiratory distress (unable to speak)',
                            'priority_on': {'no': 'P1', 'short_phrases': 'P1'},
                        },
                        {
                            'id': 'colour_change',
                            'prompt': 'Are their lips, face, or fingertips turning blue or grey?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No'},
                                {'value': 'yes', 'label': 'Yes — cyanosis / dusky'},
                            ],
                            'early_send_on': ['yes'],
                            'early_send_reason': 'Cyanosis / severe hypoxia',
                            'priority_on': {'yes': 'P1'},
                        },
                        {
                            'id': 'allergy_swelling',
                            'prompt': 'Is there facial/throat swelling or known severe allergy (anaphylaxis)?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No'},
                                {'value': 'yes', 'label': 'Yes — possible anaphylaxis'},
                            ],
                            'early_send_on': ['yes'],
                            'early_send_reason': 'Suspected anaphylaxis with airway risk',
                            'priority_on': {'yes': 'P1'},
                        },
                        {
                            'id': 'respiratory_history',
                            'prompt': 'Known asthma, COPD, or prescribed reliever/adrenaline auto-injector?',
                            'type': 'choice',
                            'options': [
                                {'value': 'asthma_inhaler', 'label': 'Asthma / reliever inhaler available'},
                                {'value': 'epipen', 'label': 'Adrenaline auto-injector available'},
                                {'value': 'none', 'label': 'None / unknown'},
                            ],
                        },
                    ],
                    'pdis': [
                        {'id': 'br_position', 'category': 'care', 'critical': True,
                         'text': 'Keep the patient sitting upright in a comfortable position; do not force them to lie flat.'},
                        {'id': 'br_meds', 'category': 'care', 'critical': False,
                         'text': 'Assist with their own prescribed reliever inhaler or adrenaline auto-injector if indicated.'},
                        {'id': 'br_access', 'category': 'access', 'critical': False,
                         'text': 'Unlock doors, secure pets, and gather current medications.'},
                    ],
                    'exit_prompts': [
                        'Call back immediately or stay on line if breathing worsens or the patient becomes unresponsive.',
                    ],
                },
                {
                    'code': 'MED-CP',
                    'title': 'Chest Pain / Discomfort',
                    'keywords': ['chest', 'heart', 'tightness', 'angina', 'cardiac', 'palpitations'],
                    'default_priority': 'P2',
                    'questions': [
                        {
                            'id': 'clammy_sob',
                            'prompt': 'Is the patient clammy/sweaty, pale, or short of breath?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No'},
                                {'value': 'yes', 'label': 'Yes'},
                            ],
                            'early_send_on': ['yes'],
                            'early_send_reason': 'Chest pain with systemic signs (clammy/SOB)',
                            'priority_on': {'yes': 'P1'},
                        },
                        {
                            'id': 'radiating',
                            'prompt': 'Does the pain radiate to the arm, jaw, neck, or back?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No'},
                                {'value': 'yes', 'label': 'Yes'},
                            ],
                            'priority_on': {'yes': 'P1'},
                        },
                        {
                            'id': 'cardiac_history',
                            'prompt': 'History of heart attack, angina, or stents?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No / unknown'},
                                {'value': 'yes', 'label': 'Yes'},
                            ],
                            'priority_on': {'yes': 'P2'},
                        },
                    ],
                    'pdis': [
                        {'id': 'cp_rest', 'category': 'care', 'critical': True,
                         'text': 'Have the patient rest sitting or semi-reclined; do not let them walk or exert themselves.'},
                        {'id': 'cp_nothing_by_mouth', 'category': 'care', 'critical': False,
                         'text': 'Do not give food or drink (prescribed angina spray/aspirin only per local clinical guidance).'},
                        {'id': 'cp_access', 'category': 'access', 'critical': False,
                         'text': 'Unlock entrance doors and have medication list ready for paramedics.'},
                    ],
                    'exit_prompts': [
                        'Watch closely for collapse or abnormal breathing and alert immediately if condition changes.',
                    ],
                },
                {
                    'code': 'MED-TR',
                    'title': 'Bleeding / Major Trauma',
                    'keywords': ['bleeding', 'laceration', 'crash', 'mvc', 'stab', 'crush', 'amputation'],
                    'default_priority': 'P2',
                    'questions': [
                        {
                            'id': 'bleeding_controlled',
                            'prompt': 'Is bleeding controlled with direct pressure?',
                            'type': 'choice',
                            'options': [
                                {'value': 'yes', 'label': 'Yes — controlled / minor'},
                                {'value': 'no', 'label': 'No — soaking through / spurting'},
                            ],
                            'early_send_on': ['no'],
                            'early_send_reason': 'Uncontrolled haemorrhage',
                            'priority_on': {'no': 'P1'},
                        },
                        {
                            'id': 'high_mechanism',
                            'prompt': 'High-energy mechanism (fall >3m, high-speed crash, penetrating injury, entrapment)?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No'},
                                {'value': 'yes', 'label': 'Yes — high-energy mechanism'},
                            ],
                            'early_send_on': ['yes'],
                            'early_send_reason': 'High-energy trauma mechanism',
                            'priority_on': {'yes': 'P1'},
                        },
                        {
                            'id': 'scene_safe',
                            'prompt': 'Is the scene safe from traffic, weapons, or ongoing hazard?',
                            'type': 'choice',
                            'options': [
                                {'value': 'yes', 'label': 'Yes — scene safe'},
                                {'value': 'no', 'label': 'No — active hazard'},
                            ],
                            'hazard_on': {'no': 'Scene hazard reported at trauma incident'},
                            'multi_agency_on': {'no': 'police'},
                        },
                    ],
                    'pdis': [
                        {'id': 'tr_pressure', 'category': 'care', 'critical': True,
                         'text': 'Apply firm, continuous direct pressure to the bleeding site with a clean cloth or bandage.'},
                        {'id': 'tr_impaled', 'category': 'safety', 'critical': True,
                         'text': 'Do not remove any impaled objects; pad around them instead.'},
                        {'id': 'tr_warmth', 'category': 'care', 'critical': False,
                         'text': 'Keep the patient still and warm; do not move unless in immediate danger.'},
                    ],
                    'exit_prompts': [
                        'Confirm scene safety for incoming crews and note any multi-agency requirements.',
                    ],
                },
                {
                    'code': 'MED-UN',
                    'title': 'Unconscious / Altered Consciousness',
                    'keywords': ['unconscious', 'fainted', 'unresponsive', 'overdose', 'diabetic', 'stroke'],
                    'default_priority': 'P1',
                    'questions': [
                        {
                            'id': 'stroke_signs',
                            'prompt': 'Any facial droop, arm weakness, or slurred speech (FAST signs)?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No / unable to assess'},
                                {'value': 'yes', 'label': 'Yes — suspected stroke'},
                            ],
                            'early_send_on': ['yes'],
                            'early_send_reason': 'Positive stroke screening signs',
                            'priority_on': {'yes': 'P1'},
                        },
                        {
                            'id': 'possible_overdose',
                            'prompt': 'Suspected poisoning, overdose, or hypoglycaemia (diabetes)?',
                            'type': 'choice',
                            'options': [
                                {'value': 'none', 'label': 'No / unknown'},
                                {'value': 'overdose', 'label': 'Suspected overdose'},
                                {'value': 'diabetic', 'label': 'Known diabetic'},
                            ],
                        },
                    ],
                    'pdis': [
                        {'id': 'un_recovery', 'category': 'care', 'critical': True,
                         'text': 'If breathing normally, place the patient on their side (recovery position) and keep airway clear.'},
                        {'id': 'un_nothing_mouth', 'category': 'safety', 'critical': True,
                         'text': 'Do not give anything by mouth to an unconscious or drowsy patient.'},
                        {'id': 'un_monitor', 'category': 'care', 'critical': False,
                         'text': 'Monitor breathing continuously; start CPR immediately if breathing stops or becomes gasping.'},
                    ],
                    'exit_prompts': [
                        'Stay with the patient until responders arrive.',
                    ],
                },
                {
                    'code': 'MED-SZ',
                    'title': 'Seizure / Fitting',
                    'keywords': ['seizure', 'fit', 'convulsion', 'epilepsy'],
                    'default_priority': 'P2',
                    'questions': [
                        {
                            'id': 'still_fitting',
                            'prompt': 'Is the patient actively fitting right now or >5 minutes?',
                            'type': 'choice',
                            'options': [
                                {'value': 'stopped', 'label': 'Stopped — recovering'},
                                {'value': 'active', 'label': 'Actively fitting now'},
                                {'value': 'prolonged', 'label': 'Continuous >5 min or repeated'},
                            ],
                            'early_send_on': ['prolonged'],
                            'early_send_reason': 'Prolonged / status seizure',
                            'priority_on': {'prolonged': 'P1', 'active': 'P2'},
                        },
                        {
                            'id': 'pregnant_or_head_injury',
                            'prompt': 'Is the patient pregnant, diabetic, or sustained a head injury?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No / unknown'},
                                {'value': 'yes', 'label': 'Yes'},
                            ],
                            'priority_on': {'yes': 'P1'},
                        },
                    ],
                    'pdis': [
                        {'id': 'sz_clear', 'category': 'safety', 'critical': True,
                         'text': 'Clear hard or sharp objects away and cushion the head; do not restrain movements.'},
                        {'id': 'sz_mouth', 'category': 'safety', 'critical': True,
                         'text': 'Do not put anything into the patient’s mouth.'},
                        {'id': 'sz_post', 'category': 'care', 'critical': False,
                         'text': 'Once movements stop, roll onto their side and verify normal breathing.'},
                    ],
                    'exit_prompts': [
                        'Note the time the seizure started and ended for responders.',
                    ],
                },
                {
                    'code': 'MED-FL',
                    'title': 'Fall / Injury / General Medical',
                    'keywords': ['fall', 'pain', 'fracture', 'fever', 'abdominal', 'sick', 'dizzy'],
                    'default_priority': 'P3',
                    'questions': [
                        {
                            'id': 'head_or_neck',
                            'prompt': 'Any head strike, neck/back pain, or blood thinners (anticoagulants)?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No'},
                                {'value': 'yes', 'label': 'Yes'},
                            ],
                            'priority_on': {'yes': 'P2'},
                        },
                        {
                            'id': 'able_to_move',
                            'prompt': 'Is the patient trapped, unable to get up, or in severe pain?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No — mild/moderate'},
                                {'value': 'yes', 'label': 'Yes — severe pain / immobile'},
                            ],
                            'priority_on': {'yes': 'P2'},
                        },
                    ],
                    'pdis': [
                        {'id': 'fl_still', 'category': 'care', 'critical': False,
                         'text': 'Keep the patient comfortable and still; cover with a blanket to keep warm.'},
                        {'id': 'fl_access', 'category': 'access', 'critical': False,
                         'text': 'Unlock doors, secure pets, and have Medicare/medication details ready.'},
                    ],
                    'exit_prompts': [
                        'Advise caller to ring back immediately if consciousness, breathing, or bleeding changes.',
                    ],
                },
            ],
        },
    },
    {
        'code': 'FIRE-STARTER',
        'discipline': 'fire',
        'name': 'Fire & Rescue Starter Protocol',
        'definition': {
            'discipline_label': 'Fire & Rescue',
            'case_entry': [
                {
                    'id': 'trapped_or_injured',
                    'prompt': 'Is anyone trapped, unaccounted for, or injured?',
                    'type': 'choice',
                    'options': [
                        {'value': 'no', 'label': 'No — all accounted for'},
                        {'value': 'injured', 'label': 'Yes — injured (not trapped)'},
                        {'value': 'trapped', 'label': 'Yes — person(s) trapped'},
                        {'value': 'unknown', 'label': 'Unknown'},
                    ],
                    'early_send_on': ['trapped', 'injured'],
                    'early_send_reason': 'Persons trapped or injured at fire/rescue scene',
                    'priority_on': {'trapped': 'P1', 'injured': 'P1'},
                    'multi_agency_on': {'trapped': 'medical', 'injured': 'medical'},
                },
                {
                    'id': 'flames_or_smoke',
                    'prompt': 'Are flames or heavy smoke visible right now?',
                    'type': 'choice',
                    'options': [
                        {'value': 'flames', 'label': 'Active flames visible'},
                        {'value': 'heavy_smoke', 'label': 'Heavy / dark smoke'},
                        {'value': 'light_smoke', 'label': 'Light smoke or burning smell only'},
                        {'value': 'none', 'label': 'None visible (alarm only)'},
                    ],
                    'early_send_on': ['flames', 'heavy_smoke'],
                    'early_send_reason': 'Active flames or heavy smoke reported',
                    'priority_on': {'flames': 'P1', 'heavy_smoke': 'P1', 'light_smoke': 'P2'},
                },
                {
                    'id': 'site_hazards',
                    'prompt': 'Any known hazards (LPG/gas cylinders, chemicals, solar/battery, downed powerlines)?',
                    'type': 'text',
                    'placeholder': 'e.g. 9kg LPG bottles, roof solar, fuel drum',
                },
            ],
            'complaints': [
                {
                    'code': 'FIRE-STR',
                    'title': 'Structure Fire',
                    'keywords': ['house', 'building', 'kitchen', 'roof', 'commercial', 'apartment'],
                    'default_priority': 'P1',
                    'early_send': True,
                    'early_send_reason': 'Reported structure fire',
                    'questions': [
                        {
                            'id': 'building_type',
                            'prompt': 'Type of structure?',
                            'type': 'choice',
                            'options': [
                                {'value': 'house', 'label': 'Single house / unit'},
                                {'value': 'multi_storey', 'label': 'Multi-storey / apartment'},
                                {'value': 'commercial', 'label': 'Commercial / industrial / school'},
                                {'value': 'shed', 'label': 'Shed / outbuilding'},
                            ],
                        },
                        {
                            'id': 'evacuated',
                            'prompt': 'Have all occupants evacuated outside?',
                            'type': 'choice',
                            'options': [
                                {'value': 'yes', 'label': 'Yes — everyone outside'},
                                {'value': 'in_progress', 'label': 'Evacuating now'},
                                {'value': 'no', 'label': 'No — people still inside'},
                            ],
                            'early_send_on': ['no'],
                            'early_send_reason': 'Occupants still inside burning structure',
                            'priority_on': {'no': 'P1'},
                        },
                        {
                            'id': 'fire_location',
                            'prompt': 'Where in the building is the fire/smoke?',
                            'type': 'text',
                            'placeholder': 'e.g. kitchen stove, roof space, level 2',
                        },
                    ],
                    'pdis': [
                        {'id': 'fs_evac', 'category': 'safety', 'critical': True,
                         'text': 'Evacuate everyone immediately, stay low under smoke, and close doors behind you if safe.'},
                        {'id': 'fs_no_reenter', 'category': 'safety', 'critical': True,
                         'text': 'Do NOT re-enter the building for pets or belongings.'},
                        {'id': 'fs_meet', 'category': 'access', 'critical': False,
                         'text': 'Assemble at a safe distance clear of driveways and meet fire crews with headcount.'},
                    ],
                    'exit_prompts': [
                        'Confirm clear access for fire appliances and nearest cross-street.',
                    ],
                },
                {
                    'code': 'FIRE-BUSH',
                    'title': 'Bush / Grass / Scrub Fire',
                    'keywords': ['bush', 'grass', 'scrub', 'tree', 'paddock', 'wildfire'],
                    'default_priority': 'P2',
                    'questions': [
                        {
                            'id': 'threatening_assets',
                            'prompt': 'Is the fire threatening buildings, fences, vehicles, or roads?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No — contained to open area'},
                                {'value': 'yes', 'label': 'Yes — threatening assets/structures'},
                            ],
                            'early_send_on': ['yes'],
                            'early_send_reason': 'Bush/grass fire threatening structures',
                            'priority_on': {'yes': 'P1'},
                        },
                        {
                            'id': 'size_spread',
                            'prompt': 'Approximate size and spread rate?',
                            'type': 'choice',
                            'options': [
                                {'value': 'small_slow', 'label': 'Small / slow moving'},
                                {'value': 'moderate', 'label': 'Moderate — spreading in grass/scrub'},
                                {'value': 'large_fast', 'label': 'Large / fast-moving / windy'},
                            ],
                            'early_send_on': ['large_fast'],
                            'early_send_reason': 'Fast-moving vegetation fire',
                            'priority_on': {'large_fast': 'P1', 'moderate': 'P2'},
                        },
                    ],
                    'pdis': [
                        {'id': 'fb_upwind', 'category': 'safety', 'critical': True,
                         'text': 'Move upwind and well clear of the fire front and heavy smoke.'},
                        {'id': 'fb_access', 'category': 'access', 'critical': False,
                         'text': 'Keep gates unlocked and access tracks clear for incoming fire appliances.'},
                    ],
                    'exit_prompts': [
                        'Note nearest cross-road, landmark, or gate access for crews.',
                    ],
                },
                {
                    'code': 'FIRE-VEH',
                    'title': 'Vehicle Fire',
                    'keywords': ['car', 'truck', 'vehicle', 'ev', 'engine', 'bus'],
                    'default_priority': 'P2',
                    'questions': [
                        {
                            'id': 'occupants_out',
                            'prompt': 'Are all occupants safely out of the vehicle?',
                            'type': 'choice',
                            'options': [
                                {'value': 'yes', 'label': 'Yes — all out'},
                                {'value': 'no', 'label': 'No — person inside'},
                            ],
                            'early_send_on': ['no'],
                            'early_send_reason': 'Occupant inside burning vehicle',
                            'priority_on': {'no': 'P1'},
                            'multi_agency_on': {'no': 'medical'},
                        },
                        {
                            'id': 'fuel_type',
                            'prompt': 'Vehicle fuel / propulsion type if known?',
                            'type': 'choice',
                            'options': [
                                {'value': 'petrol_diesel', 'label': 'Petrol / diesel'},
                                {'value': 'ev_hybrid', 'label': 'Electric / hybrid (lithium battery)'},
                                {'value': 'lpg_heavy', 'label': 'LPG / heavy truck / tanker'},
                                {'value': 'unknown', 'label': 'Unknown'},
                            ],
                            'hazard_on': {
                                'ev_hybrid': 'EV/Hybrid lithium-ion battery fire hazard',
                                'lpg_heavy': 'LPG / heavy vehicle tank hazard',
                            },
                            'priority_on': {'lpg_heavy': 'P1'},
                        },
                        {
                            'id': 'near_exposure',
                            'prompt': 'Is it inside a garage/carpark or next to buildings/bushland?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No — open roadway'},
                                {'value': 'yes', 'label': 'Yes — exposure risk'},
                            ],
                            'priority_on': {'yes': 'P1'},
                        },
                    ],
                    'pdis': [
                        {'id': 'fv_clear', 'category': 'safety', 'critical': True,
                         'text': 'Keep everyone well back (at least 30m) and upwind of toxic smoke and potential tyre/strut ruptures.'},
                        {'id': 'fv_traffic', 'category': 'safety', 'critical': False,
                         'text': 'Stay off the carriageway; do not attempt to open the bonnet.'},
                    ],
                    'exit_prompts': [
                        'Confirm direction of travel / lane blockage for traffic control.',
                    ],
                },
                {
                    'code': 'FIRE-HAZ',
                    'title': 'Hazmat / Gas Leak / Chemical Spill',
                    'keywords': ['gas', 'chemical', 'spill', 'fumes', 'odour', 'hazmat', 'lpg'],
                    'default_priority': 'P1',
                    'questions': [
                        {
                            'id': 'indoor_outdoor',
                            'prompt': 'Is the leak/spill indoors or outdoors?',
                            'type': 'choice',
                            'options': [
                                {'value': 'indoor', 'label': 'Indoors / confined space'},
                                {'value': 'outdoor', 'label': 'Outdoors / open air'},
                            ],
                            'priority_on': {'indoor': 'P1'},
                        },
                        {
                            'id': 'people_symptomatic',
                            'prompt': 'Is anyone feeling dizzy, nauseous, or having breathing irritation?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No'},
                                {'value': 'yes', 'label': 'Yes — symptomatic people'},
                            ],
                            'early_send_on': ['yes'],
                            'early_send_reason': 'Symptomatic exposure at hazmat incident',
                            'priority_on': {'yes': 'P1'},
                            'multi_agency_on': {'yes': 'medical'},
                        },
                    ],
                    'pdis': [
                        {'id': 'fh_evac', 'category': 'safety', 'critical': True,
                         'text': 'Evacuate the area immediately and move upwind.'},
                        {'id': 'fh_ignition', 'category': 'safety', 'critical': True,
                         'text': 'Do NOT operate light switches, phones inside the leak zone, vehicles, or open flames.'},
                    ],
                    'exit_prompts': [
                        'Record UN number, placard, or chemical name if safely visible from a distance.',
                    ],
                },
                {
                    'code': 'FIRE-AFA',
                    'title': 'Automatic Fire Alarm / Investigation',
                    'keywords': ['alarm', 'smoke detector', 'fip', 'sprinkler', 'afa'],
                    'default_priority': 'P3',
                    'questions': [
                        {
                            'id': 'confirmed_fire',
                            'prompt': 'Is there any confirmation of smoke, smell, or sprinkler activation?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No — alarm sounding only'},
                                {'value': 'yes', 'label': 'Yes — smoke/sprinkler/fire confirmed'},
                            ],
                            'early_send_on': ['yes'],
                            'early_send_reason': 'Alarm with confirmed smoke/fire',
                            'priority_on': {'yes': 'P1'},
                        },
                        {
                            'id': 'keyholder_onsite',
                            'prompt': 'Is a warden or keyholder on site at the Fire Indicator Panel?',
                            'type': 'choice',
                            'options': [
                                {'value': 'yes', 'label': 'Yes'},
                                {'value': 'no', 'label': 'No / unattended'},
                            ],
                        },
                    ],
                    'pdis': [
                        {'id': 'fa_evac', 'category': 'safety', 'critical': False,
                         'text': 'Treat the alarm as real until fire crews confirm otherwise; evacuate per site plan.'},
                        {'id': 'fa_panel', 'category': 'access', 'critical': False,
                         'text': 'Do not reset the Fire Indicator Panel before crews inspect the zone.'},
                    ],
                    'exit_prompts': [
                        'Note panel zone / building wing if known.',
                    ],
                },
            ],
        },
    },
    {
        'code': 'POL-STARTER',
        'discipline': 'police',
        'name': 'Police / Security Starter Protocol',
        'definition': {
            'discipline_label': 'Police / Security',
            'case_entry': [
                {
                    'id': 'weapon_or_threat',
                    'prompt': 'Is there an immediate threat to life or a weapon involved?',
                    'type': 'choice',
                    'options': [
                        {'value': 'no', 'label': 'No'},
                        {'value': 'possible', 'label': 'Possible / threats made'},
                        {'value': 'yes', 'label': 'Yes — weapon seen or active violence'},
                        {'value': 'unknown', 'label': 'Unknown'},
                    ],
                    'early_send_on': ['yes'],
                    'early_send_reason': 'Weapon or immediate threat to life',
                    'priority_on': {'yes': 'P1', 'possible': 'P2'},
                    'hazard_on': {'yes': 'Weapon / active violence reported'},
                },
                {
                    'id': 'suspect_present',
                    'prompt': 'Is the suspect / person of interest still on scene?',
                    'type': 'choice',
                    'options': [
                        {'value': 'yes', 'label': 'Yes — still on scene'},
                        {'value': 'just_left', 'label': 'Just left (<5 min)'},
                        {'value': 'no', 'label': 'No — left earlier'},
                        {'value': 'unknown', 'label': 'Unknown'},
                    ],
                    'priority_on': {'yes': 'P2'},
                },
                {
                    'id': 'medical_needed',
                    'prompt': 'Is anyone injured and needing medical assistance?',
                    'type': 'choice',
                    'options': [
                        {'value': 'no', 'label': 'No'},
                        {'value': 'yes', 'label': 'Yes — medical required'},
                    ],
                    'multi_agency_on': {'yes': 'medical'},
                    'priority_on': {'yes': 'P1'},
                },
            ],
            'complaints': [
                {
                    'code': 'POL-ASLT',
                    'title': 'Assault / Violence in Progress',
                    'keywords': ['assault', 'fight', 'attack', 'domestic', 'weapon', 'knife'],
                    'default_priority': 'P1',
                    'early_send': True,
                    'early_send_reason': 'Violence in progress',
                    'questions': [
                        {
                            'id': 'caller_safe',
                            'prompt': 'Is the caller in a safe location right now?',
                            'type': 'choice',
                            'options': [
                                {'value': 'yes', 'label': 'Yes — safe'},
                                {'value': 'no', 'label': 'No — still at risk'},
                            ],
                            'priority_on': {'no': 'P1'},
                        },
                        {
                            'id': 'people_involved',
                            'prompt': 'How many people are involved and any description/direction of travel?',
                            'type': 'text',
                            'placeholder': 'e.g. 2 males, dark hoodie, heading east',
                        },
                    ],
                    'pdis': [
                        {'id': 'pa_safe', 'category': 'safety', 'critical': True,
                         'text': 'Move to a safe location immediately; lock doors if indoors and do not intervene physically.'},
                        {'id': 'pa_line', 'category': 'care', 'critical': False,
                         'text': 'Stay on the line if safe to do so and report any changes or weapon sightings.'},
                    ],
                    'exit_prompts': [
                        'Confirm safe approach route for attending units.',
                    ],
                },
                {
                    'code': 'POL-DIST',
                    'title': 'Disturbance / Trespass / Anti-Social',
                    'keywords': ['disturbance', 'trespass', 'drunk', 'argument', 'security', 'noise'],
                    'default_priority': 'P3',
                    'questions': [
                        {
                            'id': 'physical_escalation',
                            'prompt': 'Is it verbal only or escalating to physical confrontation/property damage?',
                            'type': 'choice',
                            'options': [
                                {'value': 'verbal', 'label': 'Verbal only'},
                                {'value': 'escalating', 'label': 'Escalating / property damage'},
                            ],
                            'priority_on': {'escalating': 'P2'},
                        },
                        {
                            'id': 'security_onsite',
                            'prompt': 'Is venue/site security already on scene?',
                            'type': 'choice',
                            'options': [
                                {'value': 'yes', 'label': 'Yes'},
                                {'value': 'no', 'label': 'No'},
                            ],
                        },
                    ],
                    'pdis': [
                        {'id': 'pd_distance', 'category': 'safety', 'critical': False,
                         'text': 'Maintain a safe distance and avoid confronting the individual(s).'},
                        {'id': 'pd_observe', 'category': 'scene', 'critical': False,
                         'text': 'Note clothing, vehicle registration, and direction of travel if they leave.'},
                    ],
                    'exit_prompts': [
                        'Advise caller to call back immediately if weapons appear or violence starts.',
                    ],
                },
                {
                    'code': 'POL-MISS',
                    'title': 'Missing / Vulnerable Person',
                    'keywords': ['missing', 'child', 'lost', 'dementia', 'vulnerable', 'welfare'],
                    'default_priority': 'P2',
                    'questions': [
                        {
                            'id': 'high_risk',
                            'prompt': 'High-risk vulnerability (young child, dementia, medical risk, near water/hazards)?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No'},
                                {'value': 'yes', 'label': 'Yes — high-risk missing person'},
                            ],
                            'early_send_on': ['yes'],
                            'early_send_reason': 'High-risk missing / vulnerable person',
                            'priority_on': {'yes': 'P1'},
                        },
                        {
                            'id': 'last_seen',
                            'prompt': 'Last seen time, exact location, and clothing description',
                            'type': 'text',
                            'placeholder': 'e.g. 10 min ago near Gate 3, red cap, blue shorts',
                        },
                    ],
                    'pdis': [
                        {'id': 'pm_check', 'category': 'scene', 'critical': True,
                         'text': 'Check immediate hazards (water, vehicles, exits) while keeping one adult at the last seen point.'},
                        {'id': 'pm_photo', 'category': 'scene', 'critical': False,
                         'text': 'Have a recent photo ready and keep the callback phone line free.'},
                    ],
                    'exit_prompts': [
                        'Notify immediately if the person is located.',
                    ],
                },
                {
                    'code': 'POL-TRAF',
                    'title': 'Traffic Crash / Road Hazard',
                    'keywords': ['crash', 'collision', 'traffic', 'debris', 'road', 'vehicle'],
                    'default_priority': 'P2',
                    'questions': [
                        {
                            'id': 'road_blocked',
                            'prompt': 'Are live traffic lanes blocked or is there a secondary crash risk?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No — off carriageway'},
                                {'value': 'yes', 'label': 'Yes — live lanes blocked'},
                            ],
                            'priority_on': {'yes': 'P2'},
                        },
                        {
                            'id': 'fuel_or_fire',
                            'prompt': 'Any fuel spill, smoke, or entrapment?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No'},
                                {'value': 'yes', 'label': 'Yes'},
                            ],
                            'early_send_on': ['yes'],
                            'early_send_reason': 'Traffic crash with fire/fuel/entrapment',
                            'priority_on': {'yes': 'P1'},
                            'multi_agency_on': {'yes': 'fire'},
                        },
                    ],
                    'pdis': [
                        {'id': 'pt_safe', 'category': 'safety', 'critical': True,
                         'text': 'Turn on hazard lights and move uninjured people well off the carriageway behind barriers.'},
                    ],
                    'exit_prompts': [
                        'Confirm direction of travel and nearest intersection or kilometre marker.',
                    ],
                },
                {
                    'code': 'POL-SUSP',
                    'title': 'Suspicious Activity / Unattended Item',
                    'keywords': ['suspicious', 'package', 'bag', 'bomb', 'unattended', 'perimeter'],
                    'default_priority': 'P2',
                    'questions': [
                        {
                            'id': 'unattended_item',
                            'prompt': 'Is this an unattended/suspicious item or a suspicious person?',
                            'type': 'choice',
                            'options': [
                                {'value': 'person', 'label': 'Suspicious person / vehicle'},
                                {'value': 'item', 'label': 'Unattended / suspicious item'},
                            ],
                            'hazard_on': {'item': 'Unattended / suspicious item reported'},
                        },
                        {
                            'id': 'threat_indicators',
                            'prompt': 'Any threat message, wires, odour, or deliberate concealment?',
                            'type': 'choice',
                            'options': [
                                {'value': 'no', 'label': 'No'},
                                {'value': 'yes', 'label': 'Yes — high-concern indicators'},
                            ],
                            'early_send_on': ['yes'],
                            'early_send_reason': 'Suspicious item with threat indicators',
                            'priority_on': {'yes': 'P1'},
                        },
                    ],
                    'pdis': [
                        {'id': 'ps_touch', 'category': 'safety', 'critical': True,
                         'text': 'Do NOT touch, move, or open the item; clear people away from the immediate area.'},
                        {'id': 'ps_radio', 'category': 'safety', 'critical': False,
                         'text': 'Avoid transmitting on handheld radios directly next to a suspect package.'},
                    ],
                    'exit_prompts': [
                        'Establish a clear cordon point and meet responding officers.',
                    ],
                },
            ],
        },
    },
]
