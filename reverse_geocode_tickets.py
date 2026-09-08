"""Reverse geocode ticket lat/lng -> CSV for backend update.

Uses OpenStreetMap Nominatim (Google key is referer-restricted for Geocoding API).
"""

import csv
import json
import ssl
import time
import urllib.parse
import urllib.request
from pathlib import Path

INPUT_CSV = Path(r"D:\Route optim\tickets_lat_lng.csv")
OUTPUT_CSV = Path(r"D:\Route optim\tickets_with_google_address.csv")
NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"
USER_AGENT = "FieldEzRouteOptim/1.0 (address-backfill; contact@fieldez.com)"


def parse_nominatim(data):
    address = data.get("address", {})
    house = address.get("house_number", "")
    road = address.get("road", "")
    street = f"{house} {road}".strip() if house or road else ""
    city = (
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("suburb")
        or address.get("county")
        or ""
    )
    state = address.get("state", "")
    postal_code = address.get("postcode", "")
    country = address.get("country", "")
    formatted = data.get("display_name", "")
    if not formatted and street:
        parts = [p for p in [street, city, state, postal_code, country] if p]
        formatted = ", ".join(parts)
    return {
        "geocode_status": "OK",
        "geocode_source": "OpenStreetMap/Nominatim",
        "google_formatted_address": formatted,
        "google_street": street,
        "google_city": city,
        "google_state": state,
        "google_postal_code": postal_code,
        "google_country": country,
        "suggested_fc_bus_address": formatted,
    }


def geocode(lat, lng):
    query = urllib.parse.urlencode(
        {
            "lat": lat,
            "lon": lng,
            "format": "jsonv2",
            "addressdetails": "1",
        }
    )
    url = f"{NOMINATIM_URL}?{query}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    if data.get("error"):
        return {
            "geocode_status": "ERROR",
            "geocode_source": "OpenStreetMap/Nominatim",
            "google_formatted_address": "",
            "google_street": "",
            "google_city": "",
            "google_state": "",
            "google_postal_code": "",
            "google_country": "",
            "suggested_fc_bus_address": "",
        }
    return parse_nominatim(data)


def main():
    with INPUT_CSV.open(newline="", encoding="utf-8") as f_in:
        reader = csv.DictReader(f_in)
        rows = list(reader)

    extra_fields = [
        "geocode_status",
        "geocode_source",
        "google_formatted_address",
        "google_street",
        "google_city",
        "google_state",
        "google_postal_code",
        "google_country",
        "suggested_fc_bus_address",
    ]
    fieldnames = list(rows[0].keys()) + extra_fields if rows else []

    for i, row in enumerate(rows):
        existing = (row.get("fc_bus_address") or "").strip().strip('"')
        if existing:
            row["geocode_status"] = "SKIPPED_HAS_ADDRESS"
            row["geocode_source"] = ""
            row["google_formatted_address"] = existing
            row["google_street"] = ""
            row["google_city"] = row.get("fc_city", "")
            row["google_state"] = row.get("fc_state", "")
            row["google_postal_code"] = row.get("fc_zipcode", "")
            row["google_country"] = ""
            row["suggested_fc_bus_address"] = existing
            continue

        lat = row.get("fc_latitude", "").strip()
        lng = row.get("fc_longitude", "").strip()
        print(f"[{i + 1}/{len(rows)}] {row.get('ft_ticket_no')} ({lat}, {lng})")
        try:
            geo = geocode(lat, lng)
        except Exception as exc:
            print(f"  ERROR: {exc}")
            geo = {
                "geocode_status": "REQUEST_ERROR",
                "geocode_source": "OpenStreetMap/Nominatim",
                "google_formatted_address": "",
                "google_street": "",
                "google_city": "",
                "google_state": "",
                "google_postal_code": "",
                "google_country": "",
                "suggested_fc_bus_address": "",
            }
        row.update(geo)
        time.sleep(1.1)  # Nominatim usage policy: max 1 req/sec

    with OUTPUT_CSV.open("w", newline="", encoding="utf-8") as f_out:
        writer = csv.DictWriter(f_out, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    ok = sum(1 for r in rows if r.get("geocode_status") == "OK")
    print(f"\nDone: {OUTPUT_CSV}")
    print(f"Geocoded OK: {ok}/{len(rows)}")


if __name__ == "__main__":
    main()
