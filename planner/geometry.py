from decimal import Decimal

import numpy as np
from scipy.spatial import cKDTree

from .models import Station
from .optimizer import Candidate

METRES_PER_MILE = 1609.344
CORRIDOR_MILES = 0.5
EARTH_RADIUS = 6371008.8


def _xyz(lonlat):
    longitude, latitude = np.radians(lonlat).T
    return EARTH_RADIUS * np.column_stack([
        np.cos(latitude) * np.cos(longitude),
        np.cos(latitude) * np.sin(longitude),
        np.sin(latitude),
    ])


def route_candidates(coordinates, distance_miles, *, corridor_miles=CORRIDOR_MILES):
    """Project eligible station points onto nearby route segments.

    Split sparse segments before indexing their midpoints, so a station beside
    a long straight segment is discoverable even far from the original vertices.
    """
    route = _xyz(coordinates)
    threshold = corridor_miles * METRES_PER_MILE
    edges = np.diff(route, axis=0)
    lengths = np.linalg.norm(edges, axis=1)
    steps = np.maximum(1, np.ceil(lengths / threshold).astype(int))
    split = np.concatenate([
        np.linspace(point, point + edge, count, endpoint=False)
        for point, edge, count in zip(route, edges, steps)
    ] + [route[-1:]])

    starts = split[:-1]
    vectors = np.diff(split, axis=0)
    lengths = np.linalg.norm(vectors, axis=1)
    cumulative = np.r_[0, np.cumsum(lengths)]
    if cumulative[-1] == 0:
        return []
    tree = cKDTree(starts + vectors / 2)
    points = np.asarray(coordinates)
    min_lon, min_lat = points.min(axis=0)
    max_lon, max_lat = points.max(axis=0)
    lat_padding = np.degrees(threshold / EARTH_RADIUS) * 1.01
    max_abs_lat = min(89.99, max(abs(min_lat), abs(max_lat)) + lat_padding)
    lon_padding = lat_padding / np.cos(np.radians(max_abs_lat))
    stations = list(Station.objects.filter(
        latitude__range=(min_lat - lat_padding, max_lat + lat_padding),
        longitude__range=(min_lon - lon_padding, max_lon + lon_padding),
    ))
    if not stations:
        return []
    station_xyz = _xyz([(site.longitude, site.latitude) for site in stations])
    nearby_segments = tree.query_ball_point(station_xyz, threshold * 1.51)
    candidates = []
    for site, point, indices in zip(stations, station_xyz, nearby_segments):
        if not indices:
            continue
        origin = starts[indices]
        direction = vectors[indices]
        segment_lengths = lengths[indices]
        length_squared = segment_lengths ** 2
        fraction = np.clip(
            np.einsum("ij,ij->i", point - origin, direction) / np.maximum(length_squared, 1e-12),
            0, 1,
        )
        offset = np.linalg.norm(point - origin - fraction[:, None] * direction, axis=1)
        nearest = int(np.argmin(offset))
        if offset[nearest] <= threshold:
            path_distance = cumulative[indices[nearest]] + fraction[nearest] * segment_lengths[nearest]
            mile = Decimal(str(path_distance / cumulative[-1] * float(distance_miles))).quantize(Decimal("0.001"))
            candidates.append(Candidate(mile, site.price, site, float(offset[nearest] / METRES_PER_MILE)))
    return candidates
