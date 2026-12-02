"""Address lookup through an operator-configured geocoding service."""
from __future__ import annotations

import hashlib
import logging
import os
import time
import urllib.parse

import httpx
from app.cache import get_json, set_json

log = logging.getLogger("fresh_produce_geocoding")
_cache: dict[str, tuple[float, tuple[float, float]]] = {}
_reverse_cache: dict[str, tuple[float, str]] = {}


def _provider_url(value: str, setting: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{setting} must be a full URL beginning with http:// or https://")
    return value


async def reverse_geocode_point(latitude: float, longitude: float, shared_cache=None) -> str | None:
    """Resolve coordinates to a display address through the configured provider."""
    endpoint = os.getenv("GEOCODER_REVERSE_URL", os.getenv("GEOCODER_URL", "")).strip()
    if not endpoint:
        return None
    endpoint = _provider_url(endpoint, "GEOCODER_REVERSE_URL")
    cache_key = hashlib.sha256(f"{endpoint}|{latitude:.5f}|{longitude:.5f}".encode()).hexdigest()
    cached = _reverse_cache.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    shared = await get_json(shared_cache, f"geocode:reverse:{cache_key}")
    if isinstance(shared, str) and shared:
        _reverse_cache[cache_key] = (time.monotonic() + 86_400, shared)
        return shared
    if len(_reverse_cache) > 2000:
        _reverse_cache.clear()
    api_key = os.getenv("GEOCODER_API_KEY", "").strip()
    key_param = os.getenv("GEOCODER_API_KEY_PARAM", "key").strip()
    if "{latitude}" in endpoint or "{longitude}" in endpoint:
        url = endpoint.replace("{latitude}", str(latitude)).replace("{longitude}", str(longitude))
        params = {key_param: api_key} if api_key and key_param else None
    else:
        url = endpoint
        combined_param = os.getenv("GEOCODER_REVERSE_QUERY_PARAM", "").strip()
        if combined_param:
            params = {combined_param: f"{latitude},{longitude}"}
        else:
            params = {
                os.getenv("GEOCODER_REVERSE_LAT_PARAM", "lat").strip() or "lat": str(latitude),
                os.getenv("GEOCODER_REVERSE_LON_PARAM", "lon").strip() or "lon": str(longitude),
            }
        format_param = os.getenv("GEOCODER_FORMAT_PARAM", "format").strip()
        if format_param:
            params[format_param] = os.getenv("GEOCODER_FORMAT", "jsonv2")
        if api_key and key_param:
            params[key_param] = api_key
    headers = {"User-Agent": os.getenv("GEOCODER_USER_AGENT", "FarmFresh/1.0 (local development)")}
    api_key_header = os.getenv("GEOCODER_API_KEY_HEADER", "").strip()
    if api_key and api_key_header:
        headers[api_key_header] = api_key
    try:
        async with httpx.AsyncClient(timeout=8, headers=headers) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        # Provider URLs may contain API keys and query addresses; never log them.
        log.warning("Forward geocoding provider request failed (%s)", type(exc).__name__)
        raise
    if isinstance(payload, list):
        first = payload[0] if payload else {}
    elif isinstance(payload, dict):
        results = payload.get("results", payload.get("features", payload.get("items", [])))
        first = results[0] if results else payload
    else:
        return None
    properties = first.get("properties") or {}
    address = first.get("display_name") or first.get("formatted_address") or first.get("place_name") or properties.get("display_name")
    if not address:
        return None
    address = " ".join(str(address).split())[:500]
    _reverse_cache[cache_key] = (time.monotonic() + 86_400, address)
    await set_json(shared_cache, f"geocode:reverse:{cache_key}", address, 86_400)
    return address


async def geocode_address(address: str, shared_cache=None) -> tuple[float, float] | None:
    address = " ".join(address.split())
    endpoint = os.getenv("GEOCODER_URL", "").strip()
    if not endpoint or not address:
        return None
    endpoint = _provider_url(endpoint, "GEOCODER_URL")
    cache_key = hashlib.sha256(f"{endpoint}|{os.getenv('GEOCODER_COUNTRY_CODE', '')}|{address.casefold()}".encode()).hexdigest()
    cached = _cache.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    shared = await get_json(shared_cache, f"geocode:forward:{cache_key}")
    if isinstance(shared, list) and len(shared) == 2:
        try:
            point = (float(shared[0]), float(shared[1]))
            if -90 <= point[0] <= 90 and -180 <= point[1] <= 180:
                _cache[cache_key] = (time.monotonic() + 86_400, point)
                return point
        except (TypeError, ValueError):
            pass
    if len(_cache) > 2000:
        _cache.clear()
    api_key = os.getenv("GEOCODER_API_KEY", "").strip()
    key_param = os.getenv("GEOCODER_API_KEY_PARAM", "key").strip()
    if "{address}" in endpoint:
        url = endpoint.replace("{address}", urllib.parse.quote(address, safe=""))
        params = {key_param: api_key} if api_key and key_param else None
    else:
        url = endpoint
        query_param = os.getenv("GEOCODER_QUERY_PARAM", "q").strip() or "q"
        params = {query_param: address}
        if os.getenv("GEOCODER_FORMAT_PARAM", "format").strip():
            params[os.getenv("GEOCODER_FORMAT_PARAM", "format").strip()] = os.getenv("GEOCODER_FORMAT", "jsonv2")
        if os.getenv("GEOCODER_LIMIT_PARAM", "limit").strip():
            params[os.getenv("GEOCODER_LIMIT_PARAM", "limit").strip()] = "1"
        country = os.getenv("GEOCODER_COUNTRY_CODE", "").strip()
        if country:
            params[os.getenv("GEOCODER_COUNTRY_PARAM", "countrycodes").strip() or "countrycodes"] = country
        if api_key and key_param:
            params[key_param] = api_key
    headers = {"User-Agent": os.getenv("GEOCODER_USER_AGENT", "FarmFresh/1.0 (local development)")}
    api_key_header = os.getenv("GEOCODER_API_KEY_HEADER", "").strip()
    if api_key and api_key_header:
        headers[api_key_header] = api_key
    try:
        async with httpx.AsyncClient(timeout=8, headers=headers) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        log.warning("Reverse geocoding provider request failed (%s)", type(exc).__name__)
        raise
    if isinstance(payload, dict):
        results = payload.get("results", payload.get("features", payload.get("items", [payload])))
    else:
        results = payload
    if not results:
        return None
    first = results[0]
    if "geometry" in first:
        geometry = first.get("geometry") or {}
        coordinates = geometry.get("coordinates", [])
        if coordinates:
            lon, lat = coordinates[:2]
        elif isinstance(geometry.get("location"), dict):  # Google Geocoding API response shape
            lat = geometry["location"].get("lat")
            lon = geometry["location"].get("lng")
        else:
            return None
    else:
        lat, lon = first.get("lat", first.get("latitude")), first.get("lon", first.get("longitude"))
    if lat is None or lon is None:
        return None
    point = (float(lat), float(lon))
    if not (-90 <= point[0] <= 90 and -180 <= point[1] <= 180):
        return None
    _cache[cache_key] = (time.monotonic() + 86_400, point)
    await set_json(shared_cache, f"geocode:forward:{cache_key}", list(point), 86_400)
    return point
