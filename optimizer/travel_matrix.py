"""Travel time matrix via Google Distance Matrix, with haversine fallback."""

from __future__ import annotations

import logging
import math
from typing import Optional

import numpy as np
import requests

from optimizer.config import (
    DISTANCE_MATRIX_URL,
    GOOGLE_MAPS_API_KEY,
    MAX_DESTINATIONS_PER_REQUEST,
    MAX_ORIGINS_PER_REQUEST,
)
from optimizer.models import Location

logger = logging.getLogger("optimizer.travel_matrix")

# Earth radius in km for haversine
EARTH_RADIUS_KM = 6371.0
# Assume average speed 30 km/h for time estimate from haversine distance
AVG_SPEED_KMH = 30.0


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Return great-circle distance in km between two points."""
    lat1, lng1, lat2, lng2 = map(math.radians, [lat1, lng1, lat2, lng2])
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    c = 2 * math.asin(math.sqrt(a))
    return EARTH_RADIUS_KM * c


def haversine_time_seconds(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    """Return estimated travel time in seconds using haversine distance and average speed.

    If distance > 0, travel time must not be zero (min 60 s).
    """
    km = haversine_km(lat1, lng1, lat2, lng2)
    if km <= 0:
        return 0
    hours = km / AVG_SPEED_KMH
    sec = int(hours * 3600)
    return max(60, sec)


def build_matrix_haversine(locations: list[Location]) -> tuple[np.ndarray, np.ndarray]:
    """
    Build travel time (seconds) and distance (meters) matrices using haversine.
    Returns (time_matrix_seconds, distance_matrix_meters).
    """
    n = len(locations)
    time_mat = np.zeros((n, n), dtype=np.int64)
    dist_mat = np.zeros((n, n), dtype=np.float64)
    for i in range(n):
        for j in range(n):
            if i == j:
                continue
            km = haversine_km(
                locations[i].lat, locations[i].lng,
                locations[j].lat, locations[j].lng,
            )
            dist_mat[i, j] = km * 1000
            time_mat[i, j] = haversine_time_seconds(
                locations[i].lat, locations[i].lng,
                locations[j].lat, locations[j].lng,
            )
    return time_mat, dist_mat


def _fill_cell_haversine(
    locations: list[Location],
    time_mat: np.ndarray,
    dist_mat: np.ndarray,
    origin_idx: int,
    dest_idx: int,
) -> None:
    km = haversine_km(
        locations[origin_idx].lat, locations[origin_idx].lng,
        locations[dest_idx].lat, locations[dest_idx].lng,
    )
    dist_mat[origin_idx, dest_idx] = km * 1000
    time_mat[origin_idx, dest_idx] = haversine_time_seconds(
        locations[origin_idx].lat, locations[origin_idx].lng,
        locations[dest_idx].lat, locations[dest_idx].lng,
    )


def _google_point(location: Location) -> str:
    """Google expects latitude,longitude."""
    return f"{location.lat:.7f},{location.lng:.7f}"


def _fill_google_block(
    locations: list[Location],
    time_mat: np.ndarray,
    dist_mat: np.ndarray,
    origin_indexes: list[int],
    dest_indexes: list[int],
) -> bool:
    """Fill one origins-by-destinations block. Returns False when the request itself fails."""
    params = {
        "origins": "|".join(_google_point(locations[idx]) for idx in origin_indexes),
        "destinations": "|".join(_google_point(locations[idx]) for idx in dest_indexes),
        "mode": "driving",
        "key": GOOGLE_MAPS_API_KEY,
    }
    try:
        response = requests.get(DISTANCE_MATRIX_URL, params=params, timeout=30)
        response.raise_for_status()
        data = response.json()
    except Exception as exc:
        logger.warning("Google distance matrix request failed: %s", exc)
        return False

    status = str(data.get("status") or "")
    if status != "OK":
        logger.warning(
            "Google distance matrix status=%s error=%s",
            status,
            data.get("error_message"),
        )
        return False

    rows = data.get("rows") or []
    for row_i, origin_idx in enumerate(origin_indexes):
        elements = []
        try:
            elements = rows[row_i].get("elements") or []
        except (IndexError, AttributeError):
            elements = []
        for col_i, dest_idx in enumerate(dest_indexes):
            if origin_idx == dest_idx:
                time_mat[origin_idx, dest_idx] = 0
                dist_mat[origin_idx, dest_idx] = 0.0
                continue
            element = elements[col_i] if col_i < len(elements) else {}
            if not isinstance(element, dict) or element.get("status") != "OK":
                _fill_cell_haversine(locations, time_mat, dist_mat, origin_idx, dest_idx)
                continue
            try:
                duration = element["duration"]["value"]
                distance = element["distance"]["value"]
            except (KeyError, TypeError):
                _fill_cell_haversine(locations, time_mat, dist_mat, origin_idx, dest_idx)
                continue
            time_mat[origin_idx, dest_idx] = int(round(float(duration)))
            dist_mat[origin_idx, dest_idx] = float(distance)
    return True


def fetch_distance_matrix_api(
    locations: list[Location],
    departure_date: str,
) -> Optional[tuple[np.ndarray, np.ndarray]]:
    """
    Call Google Distance Matrix in 10x10 blocks.
    Returns (time_matrix_seconds, distance_matrix_meters) or None on failure.
    departure_date is logged only. A past date is not sent to Google.
    """
    n = len(locations)
    time_mat = np.zeros((n, n), dtype=np.int64)
    dist_mat = np.zeros((n, n), dtype=np.float64)
    if n <= 1:
        return (time_mat, dist_mat)

    logger.info(
        "Google distance matrix: locations=%d departure_date=%s",
        n,
        departure_date,
    )
    for o_start in range(0, n, MAX_ORIGINS_PER_REQUEST):
        o_end = min(o_start + MAX_ORIGINS_PER_REQUEST, n)
        origin_indexes = list(range(o_start, o_end))
        for d_start in range(0, n, MAX_DESTINATIONS_PER_REQUEST):
            d_end = min(d_start + MAX_DESTINATIONS_PER_REQUEST, n)
            dest_indexes = list(range(d_start, d_end))
            if not _fill_google_block(
                locations, time_mat, dist_mat, origin_indexes, dest_indexes
            ):
                return None
    return (time_mat, dist_mat)


def build_travel_matrix(
    locations: list[Location],
    departure_date: str,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Build travel time (seconds) and distance (meters) matrices.
    Uses Google; on failure falls back to haversine.
    Returns (time_matrix_seconds, distance_matrix_meters).
    """
    logger.info(
        "Building travel matrix: locations=%d departure_date=%s",
        len(locations),
        departure_date,
    )
    result = fetch_distance_matrix_api(locations, departure_date)
    if result is not None:
        logger.info("Travel matrix built via Google Distance Matrix API")
        return result
    logger.info("Travel matrix using haversine fallback")
    return build_matrix_haversine(locations)
