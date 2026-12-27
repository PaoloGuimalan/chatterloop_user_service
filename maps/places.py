from django.core import signing
from django.db.models import Case, Q, Value, When
from rest_framework.exceptions import ValidationError

from .models import Item, Place
from .pin_icons import get_pin_icons
from .services import get_maps_service
from .services.errors import MapsServiceError


_PLACE_TOKEN_SALT = "maps.place-search"
_PLACE_TOKEN_AGE = 24 * 60 * 60


def place_data(place):
    return {
        "place_id": str(place.pk), "name": place.name, "address": place.address,
        "latitude": place.latitude, "longitude": place.longitude, "is_verified": place.is_verified,
        "type": place.type,
        "owner_id": str(place.owner_id) if place.owner_id else None,
    }


def personal_bookmarks_by_place(actor, place_ids):
    if actor is None or not place_ids:
        return {}
    bookmarks = Item.objects.filter(entity=actor, place_id__in=place_ids).exclude(
        entity__realms__type="community",
    ).values_list("place_id", "icon_key", "use_custom_place_icon")
    return {place_id: icon_key if custom else None for place_id, icon_key, custom in bookmarks}


def local_search_results(actor, places):
    selected = personal_bookmarks_by_place(actor, [place.pk for place in places])
    icons = get_pin_icons() if any(selected.values()) else {}
    results = []
    for place in places:
        result = place_data(place)
        result["is_saved_by_viewer"] = place.pk in selected
        if icon := icons.get(selected.get(place.pk)):
            result["personal_bookmark_icon"] = icon
        results.append(result)
    return results


def search_places(query, limit, actor=None):
    local = list(Place.objects.filter(Q(name__icontains=query) | Q(address__icontains=query)).order_by(
        Case(When(name__iexact=query, then=Value(0)), When(name__istartswith=query, then=Value(1)), default=Value(2)),
        "name", "pk",
    )[:limit])
    try:
        result = get_maps_service().search_places(query, limit)
    except MapsServiceError:
        if local:
            return {"places": local_search_results(actor, local), "attribution": None}
        raise

    saved = {(place.provider, place.external_id): place for place in local}
    provider_rows = result["places"]
    candidate_keys = [(row.get("provider"), row.get("external_id")) for row in provider_rows]
    lookup = Q()
    for provider, external_id in candidate_keys:
        if provider and external_id:
            lookup |= Q(provider=provider, external_id=external_id)
    if lookup:
        matched = {(place.provider, place.external_id): place for place in Place.objects.filter(lookup)}
        for key in candidate_keys:
            if key in matched:
                saved.setdefault(key, matched[key])

    places = local_search_results(actor, list(saved.values())[:limit])
    seen = set(saved)
    for (provider, external_id), row in zip(candidate_keys, provider_rows, strict=True):
        if len(places) >= limit:
            break
        public_fields = {field: row[field] for field in ("name", "address", "latitude", "longitude")}
        result_type = row.get("type")
        public_fields["type"] = result_type if result_type in Place.Type.values else Place.Type.UNKNOWN
        if provider and external_id:
            if (provider, external_id) in seen:
                continue
            seen.add((provider, external_id))
            public_fields["place_token"] = signing.dumps(
                {**public_fields, "provider": provider, "external_id": external_id}, salt=_PLACE_TOKEN_SALT,
            )
        places.append(public_fields)
    return {**result, "places": places[:limit]}


def resolve_place(*, place_id=None, place_token=None, lock=False):
    if place_token:
        try:
            candidate = signing.loads(place_token, salt=_PLACE_TOKEN_SALT, max_age=_PLACE_TOKEN_AGE)
        except signing.BadSignature as exc:
            raise ValidationError({"place_token": "Search for the place again and select a current result."}) from exc
        place, _ = Place.objects.get_or_create(
            provider=candidate.pop("provider"), external_id=candidate.pop("external_id"), defaults=candidate,
        )
        place_id = place.pk
    if place_id is None:
        return None
    places = Place.objects.select_for_update() if lock else Place.objects.all()
    place = places.filter(pk=place_id).first()
    if place is None:
        raise ValidationError({"place_id": "This place is no longer available."})
    return place


def post_map_info(post):
    place = post.map_place if post.map_place_id else None
    if place is None and post.map_latitude is None:
        return None
    return {
        "map_view_id": str(post.pk), "post": str(post.pk), "status": True, "is_stationary": True,
        "latitude": place.latitude if place else post.map_latitude,
        "longitude": place.longitude if place else post.map_longitude,
        "place_id": str(place.pk) if place else None,
        "place": place_data(place) if place else None,
    }
