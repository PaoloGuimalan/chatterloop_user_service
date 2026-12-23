# Map Items API

These routes use the usual authenticated Django requests and are under
`/api/maps/`. Map Items store places in `map_item`, owned by an entity.
Search results and dropped pins use the same create request. Routes, post
markers, events, and public discovery have separate future integrations.

## Endpoints

| Method | Path | Use |
| --- | --- | --- |
| GET | `pin-icons/` | List active icon choices in display order. |
| GET | `items/sources/` | Get the active profile and a paginated list of joined community maps. |
| GET | `items/viewport/` | Draw items in the current view, across eligible maps or for a single owner. |
| GET | `items/` | Browse a paginated list of places for the selected group. |
| POST | `items/` | Save a place. |
| GET, PATCH, DELETE | `items/<uuid>/` | Read, edit, or delete a saved place. |

Every item includes its `source` with `entity_id`, `type`, `realm_type`,
`handle`, `name`, `avatar_url`, `is_verified`, and `map_path`. The
`is_verified` field represents the public display badge (the account's
`is_badged` for a person). Use the source avatar as the
small badge on realm pins, including on scoped realm maps. The item also
contains `can_edit`, its coordinates, and its resolved `icon` artwork.

## Sources and viewport

- `GET items/sources/` returns `personal` and paginated community `results`.
  Each source has `can_create`. Use `?can_create=true` to get just the eligible
  community options for **Save to**. Optional `q` searches community names and slugs.
  Community rows also expose `can_save_private` for the audience picker.
- Map Feed calls `items/viewport/` with `west`, `south`, `east`, `north`, and
  `zoom`. For a profile's map, also pass its `handle` (username or community
  slug) or its `entity_id`. The default feed combines your places and visible
  items from joined communities. Shared personal bookmarks are in their own list.
  Django uses the `_MAP_REALM_TYPES` allowlist for realm-backed sources and items,
  with only `community` enabled.
- For tilted or rotated views, pass the actual visible ground polygon in the
  `footprint` query parameter as URL-encoded JSON, with 3–8
  `[longitude, latitude]` vertices in perimeter order. Its bounding rectangle
  is the `west/south/east/north` above. A west longitude greater than east
  expresses a viewport that crosses the antimeridian.
- Below zoom 15, the viewport returns an empty `items` array. Oversized
  bounds at supported zooms return 400. A viewport returns up to 100 visible
  items with `truncated` indicating an additional matching item. The response
  also contains the scoped `source`, or `null` for the mixed feed.
- `GET items/` uses `scope=mine` by default and `scope=shared` for bookmarks
  shared with the viewer. Pass a community `entity_id` or profile `handle`
  instead of `scope` to browse that owner's map. Results support `q` search
  on name, description, or address and usual `page`/`page_size` pagination.

## Save and permissions

```json
{
  "name": "Trail entrance",
  "description": "Access from the main road",
  "address": "Manila",
  "latitude": 14.59,
  "longitude": 120.98,
  "icon_key": "trail",
  "audience": "private"
}
```

Only `name`, `latitude`, and `longitude` are required. Omit `entity_id`
to save to the active personal map. Send a community's `entity_id` with
`audience: "members"` to publish there as your signed-in account. A client
can include an `id` UUID and reuse it on retries. A matching retry returns
200 and a conflicting use returns 409.

Personal choices are `private` (the default) or `connections`. Community
choices are `private` for owners/admins preparing a place or `members` for
current members. A data migration registers `realm.map.item.create` and
grants it to existing built-in community Admin roles. New communities use
the Admin role template, and the Owner rule grants owners access. A
delegated creator can publish items and owners/admins manage existing ones.
Changing a pin's audience, ending a connection, blocking a source, or
leaving a realm takes effect on the next fetch.

`id`, owner, kind, and ranking cannot be changed through PATCH.
`ranking_score` is reserved for public discovery. Viewports and
entity-specific lists are unranked.

## Deploy

Run the Django migrations before enabling clients. They create `map_item`,
seed `map_pin_icons` in **Core → Variables**, and seed the community create
permission. Keep an active `pin` entry in the icon catalog. Retiring an
entry hides it from the picker and preserves artwork on saved items.

Run the isolated backend suite with
`python manage.py test maps --settings=maps.test_settings`.
