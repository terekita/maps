#!/usr/bin/env python3
"""
Walking time between consecutive destinations via OpenRouteService (foot-walking).

Set OPENROUTESERVICE_API_KEY in your environment.
Accepts place names/addresses (geocoded) or a pair of numbers as lat,lon per stop.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any

import requests

BASE = "https://api.openrouteservice.org"
COORD_PAIR = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")
# After "Name, " the rest starts with a street number — geocode that, not the POI name.
ADDRESS_AFTER_COMMA = re.compile(r"^(\d+)")


def _headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _address_only_query(text: str) -> str | None:
    """If input looks like 'Venue, 123 Street, City…', return the address part."""
    if "," not in text:
        return None
    _, rest = text.split(",", 1)
    rest = rest.strip()
    if ADDRESS_AFTER_COMMA.match(rest):
        return rest
    return None


def _feature_lonlat(f: dict[str, Any]) -> tuple[float, float]:
    geom = f.get("geometry") or {}
    coords = geom.get("coordinates")
    if not coords or len(coords) < 2:
        raise RuntimeError("Bad geocode geometry")
    return float(coords[0]), float(coords[1])


def _pick_feature_for_street(
    features: list[dict[str, Any]], street_number: str
) -> dict[str, Any] | None:
    """Prefer the hit whose housenumber / label matches the requested street #."""
    if not street_number:
        return features[0] if features else None
    for f in features:
        props = f.get("properties") or {}
        hn = str(props.get("housenumber") or "")
        label = str(props.get("label") or props.get("name") or "")
        if hn == street_number or street_number in label:
            return f
    return features[0] if features else None


def _geocode_search(text: str, api_key: str, size: int = 10) -> list[dict[str, Any]]:
    r = requests.get(
        f"{BASE}/geocode/search",
        params={"text": text, "size": size},
        headers=_headers(api_key),
        timeout=30,
    )
    if r.status_code != 200:
        try:
            err = r.json()
        except Exception:
            err = r.text
        raise RuntimeError(f"Geocode failed ({r.status_code}): {err}")
    data = r.json()
    return list(data.get("features") or [])


def geocode(text: str, api_key: str) -> tuple[float, float, str]:
    """Return (lon, lat, resolved label from API). Prefer street address over ambiguous venue names."""
    variants: list[str] = []
    addr = _address_only_query(text)
    if addr:
        variants.append(addr)
    if text not in variants:
        variants.append(text)

    street_num: str | None = None
    if addr:
        m = ADDRESS_AFTER_COMMA.match(addr.strip())
        street_num = m.group(1) if m else None

    last_err: str | None = None
    for query in variants:
        try:
            features = _geocode_search(query, api_key)
        except RuntimeError as e:
            last_err = str(e)
            continue
        if not features:
            last_err = f"No geocoding results for: {query!r}"
            continue

        chosen = (
            _pick_feature_for_street(features, street_num)
            if street_num and addr and query == addr
            else features[0]
        )
        if not chosen:
            continue

        lon, lat = _feature_lonlat(chosen)
        props = chosen.get("properties") or {}
        label = props.get("label") or props.get("name") or query
        return lon, lat, str(label)

    raise RuntimeError(last_err or f"No geocoding results for: {text!r}")


def parse_or_geocode(stop: str, api_key: str) -> tuple[float, float, str]:
    m = COORD_PAIR.match(stop)
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        # Human-friendly lat,lon → ORS needs lon,lat
        lat, lon = a, b
        label = f"{lat}, {lon}"
        return lon, lat, label
    # Keep the user's wording in the printed itinerary (coords come from geocode).
    lon, lat, _ = geocode(stop, api_key)
    return lon, lat, stop.strip()


def fetch_walking_segments(
    coordinates: list[list[float]], api_key: str
) -> list[dict[str, Any]]:
    if len(coordinates) < 2:
        raise ValueError("Need at least two coordinates.")

    # Do not set geometry=false together with instructions=false: the public API
    # often returns no `segments` for two-point routes (known ORS behavior).
    url = f"{BASE}/v2/directions/foot-walking/json"
    body: dict[str, Any] = {
        "coordinates": coordinates,
        "instructions": False,
    }
    r = requests.post(url, json=body, headers=_headers(api_key), timeout=60)
    if r.status_code != 200:
        try:
            err = r.json()
        except Exception:
            err = r.text
        raise RuntimeError(f"Directions failed ({r.status_code}): {err}")

    data = r.json()
    routes = data.get("routes") or []
    if not routes:
        err = data.get("error")
        raise RuntimeError(f"No route: {err or data}")

    route = routes[0]
    num_legs = len(coordinates) - 1
    segments = list(route.get("segments") or [])

    if len(segments) != num_legs:
        # Fallback: single leg uses top-level summary when segments are missing
        if num_legs == 1 and len(segments) == 0:
            summary = route.get("summary") or {}
            dur = summary.get("duration")
            dist = summary.get("distance")
            if dur is not None:
                segments = [{"duration": dur, "distance": dist}]

        # Fallback: multi-waypoint routes sometimes omit `segments`; request each leg.
        if len(segments) != num_legs and len(segments) == 0 and num_legs > 1:
            merged: list[dict[str, Any]] = []
            for i in range(num_legs):
                merged.extend(
                    fetch_walking_segments([coordinates[i], coordinates[i + 1]], api_key)
                )
            segments = merged

        if len(segments) != num_legs:
            raise RuntimeError(
                f"Expected {num_legs} segments, got {len(segments)}. "
                "Try different stops or coordinates; the router may have returned an unusual response."
            )
    return segments


def seconds_to_minutes(seconds: float) -> float:
    return round(float(seconds) / 60.0, 1)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Walking time in minutes between each consecutive destination (OpenRouteService)."
    )
    parser.add_argument(
        "destinations",
        nargs="*",
        help="Place names or lat,lon pairs in order (or use --json)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Read a JSON array of destination strings from stdin",
    )
    args = parser.parse_args()

    if args.json:
        raw = sys.stdin.read()
        try:
            destinations = json.loads(raw)
        except json.JSONDecodeError as e:
            print(f"Invalid JSON on stdin: {e}", file=sys.stderr)
            return 1
        if not isinstance(destinations, list) or not all(
            isinstance(x, str) for x in destinations
        ):
            print("Stdin JSON must be an array of strings.", file=sys.stderr)
            return 1
    else:
        destinations = list(args.destinations)

    if len(destinations) < 2:
        print(
            "Usage: walking_legs.py <dest1> <dest2> [dest3 ...]\n"
            "Place names are geocoded. For raw coordinates use lat,lon (e.g. 49.41,8.69).\n"
            "   or: echo '[\"A\",\"B\"]' | walking_legs.py --json",
            file=sys.stderr,
        )
        return 1

    api_key = os.environ.get("OPENROUTESERVICE_API_KEY")
    if not api_key:
        print(
            "Set OPENROUTESERVICE_API_KEY to your OpenRouteService API key.",
            file=sys.stderr,
        )
        return 1

    labels: list[str] = []
    coords: list[list[float]] = []
    try:
        for d in destinations:
            lon, lat, label = parse_or_geocode(d, api_key)
            labels.append(label)
            coords.append([lon, lat])
        segments = fetch_walking_segments(coords, api_key)
    except (ValueError, RuntimeError, requests.RequestException) as e:
        print(str(e), file=sys.stderr)
        return 1

    total_sec = 0.0
    for i, seg in enumerate(segments):
        sec = float(seg.get("duration", 0))
        total_sec += sec
        a, b = labels[i], labels[i + 1]
        dist_m = seg.get("distance")
        dist_s = f"{round(dist_m)} m" if isinstance(dist_m, (int, float)) else ""
        extra = f" · {dist_s}" if dist_s else ""
        print(f"{i + 1}. {a!r} → {b!r}")
        print(
            f"   Walking: {seconds_to_minutes(sec)} minutes ({sec:.0f}s){extra}"
        )

    print(f"\nTotal walking time: {seconds_to_minutes(total_sec)} minutes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
