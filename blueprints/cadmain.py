"""CAD Main console (Phase 1 MVP): dispatch queue + incident control."""
import logging
import os

from flask import Blueprint, current_app
from flask_login import login_required

from models import Permission
from utils.decorators import permission_required

logger = logging.getLogger(__name__)

bp = Blueprint('cadmain', __name__)

DEFAULT_TILE_URL = 'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png'
DEFAULT_TILE_ATTRIBUTION = '&copy; OpenStreetMap contributors'


def _setting(name, default=None):
    value = current_app.config.get(name)
    if value is None:
        value = os.environ.get(name)
    return default if value in (None, '') else value


def map_settings():
    """Map panel config. Enabled unless CAD_MAP_ENABLED is 0/false/no."""
    enabled = str(_setting('CAD_MAP_ENABLED', '1')).lower() not in (
        '0', 'false', 'no', 'off')
    try:
        center = [float(v) for v in
                  str(_setting('CAD_MAP_DEFAULT_CENTER', '0,0')).split(',')[:2]]
        if len(center) != 2:
            raise ValueError
    except ValueError:
        center = [0.0, 0.0]
    try:
        zoom = int(_setting('CAD_MAP_DEFAULT_ZOOM', 2))
        max_zoom = int(_setting('CAD_MAP_MAX_ZOOM', 19))
    except ValueError:
        zoom, max_zoom = 2, 19
    return {
        'enabled': enabled,
        'tile_url': _setting('CAD_MAP_TILE_URL', DEFAULT_TILE_URL),
        'attribution': _setting('CAD_MAP_TILE_ATTRIBUTION',
                                DEFAULT_TILE_ATTRIBUTION),
        'max_zoom': max_zoom,
        'center': center,
        'zoom': zoom,
    }


@bp.route('/cad-main')
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def index():
    settings = map_settings()
    return current_app.custom_render_template(
        'cadmain/index.html', title='CAD Main',
        map_enabled=settings['enabled'], map_settings=settings)


@bp.route('/cad-main/major-incidents/<int:mi_id>')
@login_required
@permission_required(Permission.VIEW_INCIDENTS)
def major_incident(mi_id):
    from core.models import MajorIncident, MajorIncidentLocation, \
        MajorIncidentMessage, MajorIncidentRole
    mi = MajorIncident.query.get_or_404(mi_id)
    return current_app.custom_render_template(
        'cadmain/major_incident.html', title=f'Major incident - {mi.name}',
        mi_id=mi.id, roles=MajorIncidentRole.ROLES,
        location_kinds=MajorIncidentLocation.KINDS,
        message_kinds=MajorIncidentMessage.KINDS,
        message_sources=MajorIncidentMessage.SOURCES,
        casualty_categories=MajorIncident.CASUALTY_CATEGORIES)
