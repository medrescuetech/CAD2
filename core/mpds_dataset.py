"""Bundled MPDS v5 default case-type dataset and searchable lookup.

Seeds ``ampds_protocols`` idempotently at startup with zero external APIs, and
provides fast ranked search by code (e.g. ``1A1``, ``2D4``, ``0D0``, ``OD1``)
or event type / description (e.g. ``Abdominal Pain``, ``Snakebite``).
"""
import csv
import os
import re

from extensions import db
from models import AMPDSProtocol

DATASET_PATH = os.path.join(os.path.dirname(__file__), 'data', 'mpds_dataset_v5.csv')

_CODE_RE = re.compile(r'^(\d+)([A-Z])(\d*)$')
_ALPHA_RE = re.compile(r'^([A-Z]+)(\d*)$')


def derive_priority(code, description=''):
    """Derive CAD2 P1-P4 priority code from an MPDS determinant code/description."""
    c = (code or '').strip().upper()
    desc_l = (description or '').lower()

    if 'pri 1' in desc_l or 'duress' in desc_l:
        return 'P1'
    if 'pri 2' in desc_l:
        return 'P2'

    m = _CODE_RE.match(c)
    if m:
        level = m.group(2)
        if level in ('E', 'D'):
            return 'P1'
        if level in ('C', 'B'):
            return 'P2'
        if level == 'A':
            return 'P3'
        if level == 'O':
            return 'P4'

    if c.startswith(('HM', 'OD', 'PO')):
        if any(k in desc_l for k in ('unconscious', 'arrest', 'severe', 'violent', 'multiple', 'acid', 'alkali')):
            return 'P1'
        if any(k in desc_l for k in ('not alert', 'abnormal', 'colour', 'color', 'tricyclic', 'cocaine', 'narcotics')):
            return 'P2'
        return 'P3'

    if c.startswith(('AA', 'AC')):
        if c.endswith('1'):
            return 'P1'
        if c.endswith('2'):
            return 'P2'
        return 'P3'

    return 'P3'


def parse_mpds_row(code, description):
    """Normalize one CSV row into AMPDSProtocol column values."""
    c = (code or '').strip().upper()
    desc = (description or '').strip()
    if ':' in desc:
        cat_raw = desc.split(':', 1)[0].strip()
    else:
        cat_raw = 'General'
    category = cat_raw[:50]

    m = _CODE_RE.match(c)
    if m:
        card_number = m.group(1)
    else:
        am = _ALPHA_RE.match(c)
        card_number = am.group(1) if am else c[:20]

    return {
        'unique_id': c[:20],
        'category': category,
        'card_number': card_number[:20],
        'priority': derive_priority(c, desc),
        'subcategory': desc[:200],
    }


def load_mpds_csv(path=None):
    """Read the bundled MPDS v5 CSV file into normalized row dicts."""
    csv_path = path or DATASET_PATH
    if not os.path.exists(csv_path):
        return []
    rows = []
    seen = set()
    with open(csv_path, newline='', encoding='utf-8-sig') as fh:
        for raw in csv.reader(fh):
            if not raw or not raw[0].strip():
                continue
            code = raw[0].strip().upper()
            if code in seen:
                continue
            seen.add(code)
            desc = raw[1].strip() if len(raw) > 1 else code
            rows.append(parse_mpds_row(code, desc))
    return rows


def ensure_default_mpds_codes(session=None):
    """Idempotently seed all bundled MPDS v5 case types into AMPDSProtocol."""
    sess = session or db.session
    rows = load_mpds_csv()
    if not rows:
        return 0
    existing = {r[0] for r in sess.query(AMPDSProtocol.unique_id).all()}
    added = 0
    for row in rows:
        if row['unique_id'] in existing:
            continue
        sess.add(AMPDSProtocol(**row))
        existing.add(row['unique_id'])
        added += 1
    if added:
        sess.flush()
    return added


def _serialize_protocol(proto):
    return {
        'code': proto.unique_id,
        'label': f'{proto.unique_id} — {proto.subcategory}',
        'description': proto.subcategory,
        'category': proto.category,
        'card_number': proto.card_number,
        'priority': proto.priority,
        'is_free_text': False,
    }


def search_case_types(query='', limit=25, session=None):
    """Search bundled MPDS case types by code (e.g. '1A1') or event type."""
    sess = session or db.session
    if sess.query(AMPDSProtocol.id).first() is None:
        ensure_default_mpds_codes(session=sess)

    limit = max(1, min(int(limit or 25), 100))
    q = (query or '').strip()
    if not q:
        rows = (sess.query(AMPDSProtocol)
                .order_by(AMPDSProtocol.id.asc())
                .limit(limit)
                .all())
        return [_serialize_protocol(r) for r in rows]

    q_upper = q.upper()
    q_lower = q.lower()
    like = f'%{q}%'
    candidates = (
        sess.query(AMPDSProtocol)
        .filter(
            db.or_(
                AMPDSProtocol.unique_id.ilike(like),
                AMPDSProtocol.subcategory.ilike(like),
                AMPDSProtocol.category.ilike(like),
                AMPDSProtocol.card_number.ilike(like),
            )
        )
        .all()
    )

    def _rank(proto):
        code_u = (proto.unique_id or '').upper()
        desc_l = (proto.subcategory or '').lower()
        cat_l = (proto.category or '').lower()
        if code_u == q_upper:
            tier = 0
        elif code_u.startswith(q_upper):
            tier = 1
        elif q_upper in code_u:
            tier = 2
        elif cat_l.startswith(q_lower) or desc_l.startswith(q_lower):
            tier = 3
        elif q_lower in cat_l:
            tier = 4
        else:
            tier = 5
        return (tier, len(code_u), code_u, proto.id)

    candidates.sort(key=_rank)
    return [_serialize_protocol(r) for r in candidates[:limit]]
