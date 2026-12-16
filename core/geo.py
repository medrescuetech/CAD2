"""Fixed incident/location coordinate parsing, validation and formatting.

Accepts decimal degrees ("-31.9523, 115.8613"), decimal with hemispheres
("31.9523 S 115.8613 E") and degrees-minutes-seconds
("31°57'08.3\"S 115°51'40.7\"E"). No live unit tracking (design 3.2).
"""
import re

COORDINATE_SOURCES = ('caller', 'map_pin', 'location_pack', 'device_gps',
                      'geocode', 'manual', 'imported')


class CoordinateError(ValueError):
    pass


def validate(lat, lon):
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        raise CoordinateError('Latitude and longitude must be numbers')
    if not -90 <= lat <= 90:
        raise CoordinateError('Latitude must be between -90 and 90')
    if not -180 <= lon <= 180:
        raise CoordinateError('Longitude must be between -180 and 180')
    return round(lat, 7), round(lon, 7)


def _part_to_decimal(text):
    text = text.strip()
    hem = None
    if text and text[-1].upper() in 'NSEW':
        hem = text[-1].upper()
        text = text[:-1].strip()
    if text and text[0].upper() in 'NSEW':
        hem = text[0].upper()
        text = text[1:].strip()
    nums = re.findall(r'-?(?:\d+(?:\.\d*)?|\.\d+)', text)
    if not nums or len(nums) > 3:
        raise CoordinateError(f'Cannot read coordinate "{text}"')
    deg = float(nums[0])
    # A dash before minutes/seconds is a separator, not a sign.
    minutes = abs(float(nums[1])) if len(nums) > 1 else 0.0
    seconds = abs(float(nums[2])) if len(nums) > 2 else 0.0
    if minutes >= 60 or seconds >= 60:
        raise CoordinateError('Minutes and seconds must be below 60')
    sign = -1 if nums[0].startswith('-') else 1
    value = abs(deg) + minutes / 60 + seconds / 3600
    if hem in ('S', 'W'):
        sign = -1
    return sign * value, hem


def parse(text):
    """Parse a coordinate string into (lat, lon) decimal degrees."""
    if text is None or not str(text).strip():
        raise CoordinateError('Coordinates are required')
    s = re.sub('[\u2212\u2012\u2013\u2014\ufe63\uff0d]', '-', str(text).strip())
    # Split on comma/semicolon, or after a latitude hemisphere letter.
    parts = re.split(r'\s*[,;]\s*', s)
    if len(parts) != 2:
        m = re.match(r'^(.*?[NSns])\s+(.*[EWew])$', s) or \
            re.match(r'^([NSns].*?)\s+([EWew].*)$', s)
        if m:
            parts = [m.group(1), m.group(2)]
        else:
            nums = s.split()
            if len(nums) == 2:
                parts = nums
    if len(parts) != 2:
        raise CoordinateError(
            'Enter coordinates as "lat, lon" (decimal or degrees/minutes/seconds)')
    lat, lat_hem = _part_to_decimal(parts[0])
    lon, lon_hem = _part_to_decimal(parts[1])
    if lat_hem and lon_hem and \
            (lat_hem in ('N', 'S')) == (lon_hem in ('N', 'S')):
        raise CoordinateError(
            'Enter one latitude (N/S) and one longitude (E/W)')
    if lat_hem in ('E', 'W') or lon_hem in ('N', 'S'):
        lat, lon = lon, lat
    return validate(lat, lon)


def _dms(value, pos, neg):
    hem = pos if value >= 0 else neg
    value = abs(value)
    deg = int(value)
    rem = (value - deg) * 60
    minutes = int(rem)
    seconds = round((rem - minutes) * 60, 1)
    if seconds >= 60:
        seconds = 0.0
        minutes += 1
    if minutes >= 60:
        minutes = 0
        deg += 1
    return f"{deg}°{minutes:02d}'{seconds:04.1f}\"{hem}"


def formats(lat, lon):
    """Display formats for a fixed coordinate pair."""
    if lat is None or lon is None:
        return None
    return {
        'decimal': f'{lat:.6f}, {lon:.6f}',
        'dms': f'{_dms(lat, "N", "S")} {_dms(lon, "E", "W")}',
        'ddm': (f"{int(abs(lat))}°{(abs(lat) % 1) * 60:06.3f}'{'N' if lat >= 0 else 'S'} "
                f"{int(abs(lon))}°{(abs(lon) % 1) * 60:06.3f}'{'E' if lon >= 0 else 'W'}"),
    }
