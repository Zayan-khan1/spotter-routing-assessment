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


def nearest_priced_station(point):
    stations = list(Station.objects.filter(latitude__isnull=False, longitude__isnull=False)
                    .order_by("opis_id").only("opis_id", "name", "city", "state", "price", "longitude", "latitude"))
    if not stations:
        return None
    positions = _xyz([(station.longitude, station.latitude) for station in stations])
    distances = np.linalg.norm(positions - _xyz([point])[0], axis=1)
    return stations[int(np.argmin(distances))]


class RouteGeometry:
    """Project stations onto the road polyline using an index shared by both searches."""

    def __init__(self, coordinates, distance_miles):
        points = np.asarray(coordinates)
        self.min_lon, self.min_lat = points.min(axis=0)
        self.max_lon, self.max_lat = points.max(axis=0)
        self.distance_miles = float(distance_miles)

        route = _xyz(points)
        edges = np.diff(route, axis=0)
        lengths = np.linalg.norm(edges, axis=1)
        # Split long edges so midpoint searches stay tight even for sparse polylines.
        counts = np.maximum(1, np.ceil(lengths / (CORRIDOR_MILES * METRES_PER_MILE)).astype(int))
        indices = np.repeat(np.arange(len(edges)), counts)
        subindices = np.arange(len(indices)) - (counts.cumsum() - counts)[indices]
        self.vectors = edges[indices] / counts[indices, None]
        self.starts = route[indices] + self.vectors * subindices[:, None]
        self.lengths = lengths[indices] / counts[indices]
        self.cumulative = np.r_[0, np.cumsum(self.lengths)]
        self.half_segment = self.lengths.max() / 2
        self.tree = cKDTree(self.starts + self.vectors / 2)

    def candidates(self, radius_miles):
        if self.cumulative[-1] == 0:
            return []
        threshold = float(radius_miles) * METRES_PER_MILE
        lat_padding = np.degrees(threshold / EARTH_RADIUS) * 1.01
        max_abs_lat = min(89.99, max(abs(self.min_lat), abs(self.max_lat)) + lat_padding)
        lon_padding = lat_padding / np.cos(np.radians(max_abs_lat))
        stations = list(Station.objects.filter(
            latitude__range=(self.min_lat - lat_padding, self.max_lat + lat_padding),
            longitude__range=(self.min_lon - lon_padding, self.max_lon + lon_padding),
        ))
        if not stations:
            return []
        points = _xyz([(site.longitude, site.latitude) for site in stations])
        # The nearest midpoint bounds the distance to the nearest segment. A closer
        # segment's midpoint cannot lie farther away than that bound + half its length.
        distances, _ = self.tree.query(points)
        radii = np.minimum(distances, threshold) + self.half_segment
        matches = self.tree.query_ball_point(points, radii)
        candidates = []
        for site, point, indices in zip(stations, points, matches):
            if not indices:
                continue
            vectors = self.vectors[indices]
            delta = point - self.starts[indices]
            fractions = np.clip(np.einsum("ij,ij->i", delta, vectors) /
                                np.maximum(self.lengths[indices] ** 2, 1e-12), 0, 1)
            offsets = np.linalg.norm(delta - fractions[:, None] * vectors, axis=1)
            nearest = int(np.argmin(offsets))
            if offsets[nearest] <= threshold:
                index = indices[nearest]
                along = self.cumulative[index] + fractions[nearest] * self.lengths[index]
                mile = Decimal(str(along / self.cumulative[-1] * self.distance_miles)).quantize(Decimal("0.001"))
                candidates.append(Candidate(mile, site.price, site, float(offsets[nearest] / METRES_PER_MILE)))
        return candidates
