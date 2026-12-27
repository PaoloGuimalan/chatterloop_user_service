from math import isfinite

import requests

from ..errors import MapsServiceError
from .quota import GeoapifyQuota


_API_URL = "https://api.geoapify.com/v1"
_ATTRIBUTION = (
    {"label": "Powered by Geoapify", "url": "https://www.geoapify.com/"},
    {"label": "© OpenStreetMap contributors", "url": "https://www.openstreetmap.org/copyright"},
)
_NO_ROUTE_MESSAGES = (
    "No path could be found",
    "No suitable edges near location",
    "Too long distance between locations",
)
_MANEUVERS = {
    "StartAt": "depart",
    "StartAtLeft": "depart",
    "StartAtRight": "depart",
    "DestinationReached": "arrive",
    "DestinationReachedLeft": "arrive",
    "DestinationReachedRight": "arrive",
    "Straight": "straight",
    "Left": "turn_left",
    "Right": "turn_right",
    "SlightLeft": "slight_left",
    "SlightRight": "slight_right",
    "SharpLeft": "sharp_left",
    "SharpRight": "sharp_right",
    "TurnAroundLeft": "u_turn",
    "TurnAroundRight": "u_turn",
    "ExitLeft": "exit_left",
    "ExitRight": "exit_right",
    "StayLeft": "keep_left",
    "StayRight": "keep_right",
    "Merge": "merge",
    "MergeLeft": "merge_left",
    "MergeRight": "merge_right",
    "Roundabout": "roundabout",
    "FerryEnter": "ferry_enter",
    "FerryExit": "ferry_exit",
}
_TURN_MANEUVERS = {
    "turn_left", "turn_right", "slight_left", "slight_right", "sharp_left",
    "sharp_right", "u_turn", "exit_left", "exit_right", "roundabout",
}
_ROAD_MODES = (
    "drive", "bus", "light_truck", "medium_truck", "truck",
    "heavy_truck", "long_truck", "truck_dangerous_goods",
)
_TRANSIT_MODES = ("transit", "approximated_transit")


def _no_route():
    return MapsServiceError("no_route", "No route was found between those points for the selected mode.", 404)


def _invalid_response():
    return MapsServiceError("invalid_provider_response", "The map service returned an invalid response.", 502)


def _response_json(response):
    try:
        data = response.json()
    except ValueError:
        raise _invalid_response() from None
    if not isinstance(data, dict):
        raise _invalid_response()
    return data


def _list(value):
    if not isinstance(value, list):
        raise ValueError
    return value


def _coordinate(value, bound):
    if type(value) not in (int, float) or not -bound <= value <= bound:
        raise ValueError
    return value


def _quantity(value):
    if type(value) not in (int, float) or not isfinite(value) or value < 0:
        raise ValueError
    return value


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value


def _step(step, coordinate_count):
    instruction = step["instruction"]
    start, end = step["from_index"], step["to_index"]
    if type(start) is not int or type(end) is not int or not 0 <= start <= end < coordinate_count:
        raise ValueError
    return {
        "instruction": _text(instruction["text"]),
        "maneuver": _MANEUVERS.get(instruction.get("type"), "continue"),
        "distance_meters": _quantity(step["distance"]),
        "duration_seconds": _quantity(step["time"]),
        "start_index": start,
        "end_index": end,
    }


class GeoapifyService:
    name = "Geoapify"
    provider = "geoapify"
    default_directions_mode = "drive"
    directions_modes = _ROAD_MODES + (
        "walk", "hike", "bicycle", "mountain_bike", "road_bike", "motorcycle", "scooter",
    ) + _TRANSIT_MODES
    avoidance_modes = {
        "tolls": _ROAD_MODES,
        "ferries": directions_modes,
        "highways": _ROAD_MODES,
    }

    def __init__(self, key):
        self._key = key

    def _request(self, endpoint, params, *, credits=1):
        quota = GeoapifyQuota()
        quota.reserve(credits)
        try:
            response = requests.get(
                f"{_API_URL}/{endpoint}",
                params={**params, "apiKey": self._key},
                timeout=(3, 8),
                allow_redirects=False,
            )
        except requests.Timeout:
            raise MapsServiceError("provider_timeout", "The map service did not respond in time.", 504) from None
        except requests.RequestException:
            raise MapsServiceError("provider_unavailable", "The map service is temporarily unavailable.", 502) from None

        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "")
            wait = int(retry_after) if retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 6 else 60
            raise MapsServiceError(
                "rate_limited", "The map request limit has been reached.", 429, retry_after=wait,
            )
        if response.status_code == 400 and endpoint == "routing":
            message = _response_json(response).get("message")
            if isinstance(message, str) and message.startswith(_NO_ROUTE_MESSAGES):
                raise _no_route()
        if response.status_code != 200:
            raise MapsServiceError("provider_unavailable", "The map service is temporarily unavailable.", 502)
        return _response_json(response), quota

    def search_places(self, query, limit):
        data, _ = self._request("geocode/search", {
            "text": query,
            "limit": limit,
            "format": "json",
            "bias": "countrycode:ph",
        })
        try:
            places = []
            for item in _list(data["results"])[:limit]:
                address = _text(item["formatted"])
                place = {
                    "name": _text(item.get("name") or item.get("address_line1") or address)[:250],
                    "address": address[:500],
                    "latitude": _coordinate(item["lat"], 90),
                    "longitude": _coordinate(item["lon"], 180),
                    "type": item.get("result_type"),
                }
                external_id = item.get("place_id")
                if isinstance(external_id, str) and external_id.strip() and len(external_id.strip()) <= 255:
                    place.update(provider=self.provider, external_id=external_id.strip())
                places.append(place)
        except (KeyError, AttributeError, TypeError, ValueError):
            raise _invalid_response() from None
        return {"places": places, "attribution": _ATTRIBUTION}

    def get_directions(self, origin, destination, purpose="preview", mode=default_directions_mode, avoid=()):
        waypoints = "|".join(f"{point['latitude']},{point['longitude']}" for point in (origin, destination))
        road_first = (mode in _ROAD_MODES or mode in ("motorcycle", "scooter")) and "ferries" not in avoid
        route_avoid = (*avoid, "ferries:1") if road_first else avoid
        try:
            recommended = self._get_route(waypoints, mode, "balanced", route_avoid)
        except MapsServiceError as exc:
            if not road_first or exc.code != "no_route":
                raise
            route_avoid = avoid
            recommended = self._get_route(waypoints, mode, "balanced", route_avoid)
        alternatives = []
        if purpose == "preview" and mode not in _TRANSIT_MODES:
            preferences = ("short",)
            if mode in _ROAD_MODES and recommended["turn_count"]:
                preferences += ("less_maneuvers",)
            for preference in preferences:
                try:
                    candidate = self._get_route(waypoints, mode, preference, route_avoid)
                except MapsServiceError as exc:
                    # A usable primary route can still be returned at the provider limit.
                    if exc.code == "no_route":
                        continue
                    break
                if any(candidate["geometry"] == route["geometry"] for route in [recommended, *alternatives]):
                    continue
                if road_first and not recommended["uses_ferry"] and candidate["uses_ferry"]:
                    continue

                if preference == "short":
                    meters_saved = round(recommended["distance_meters"] - candidate["distance_meters"])
                    if meters_saved <= 0:
                        continue
                    label = "Shorter distance"
                    reason = f"{meters_saved:,} m shorter than the recommended route."
                else:
                    turns_saved = recommended["turn_count"] - candidate["turn_count"]
                    if turns_saved <= 0:
                        continue
                    label = "Fewer turns"
                    unit = "turn" if turns_saved == 1 else "turns"
                    reason = f"{turns_saved} fewer {unit} than the recommended route."
                alternatives.append({**candidate, "preference": preference, "label": label, "reason": reason})

        return {
            **recommended,
            "preference": "balanced",
            "label": "Recommended",
            "reason": "Balances estimated travel time and distance.",
            "alternatives": alternatives,
        }

    def _get_route(self, waypoints, mode, preference, avoid):
        params = {
            "waypoints": waypoints,
            "mode": mode,
            "type": preference,
            "details": "instruction_details",
            "format": "geojson",
            "units": "metric",
        }
        if avoid:
            params["avoid"] = "|".join(avoid)
        data, quota = self._request("routing", params, credits=1 + len(avoid))
        try:
            features = _list(data["features"])
            if not features:
                raise _no_route()
            route = features[0]
            geometry = route["geometry"]
            properties = route["properties"]
            distance = _quantity(properties["distance"])
            quota.record_route_distance(distance)
            coordinates = _list(geometry["coordinates"])
            if geometry["type"] == "MultiLineString" and len(coordinates) == 1:
                coordinates = _list(coordinates[0])
            elif geometry["type"] != "LineString":
                raise ValueError
            if len(coordinates) < 2:
                raise ValueError
            for lon, lat in coordinates:
                _coordinate(lon, 180)
                _coordinate(lat, 90)
            leg, = _list(properties["legs"])
            raw_steps = _list(leg["steps"])
            steps = [_step(step, len(coordinates)) for step in raw_steps]
            return {
                "geometry": {"type": "LineString", "coordinates": coordinates},
                "distance_meters": distance,
                "duration_seconds": _quantity(properties["time"]),
                "steps": steps,
                "turn_count": sum(step["maneuver"] in _TURN_MANEUVERS for step in steps),
                "has_tolls": properties.get("toll") is True,
                "uses_ferry": properties.get("ferry") is True or any(
                    raw.get("ferry") is True or step["maneuver"] in ("ferry_enter", "ferry_exit")
                    for raw, step in zip(raw_steps, steps)
                ),
                "attribution": _ATTRIBUTION,
            }
        except (KeyError, IndexError, AttributeError, TypeError, ValueError, OverflowError):
            raise _invalid_response() from None
