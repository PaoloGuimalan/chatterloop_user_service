"""Event notifications and management activity."""

import uuid
from datetime import datetime

from django.db import transaction
from django.http import Http404
from rest_framework.exceptions import PermissionDenied
from rest_framework.utils.urls import replace_query_param

from community.access import lock_active_realm_scopes
from community.admin_notifications import _notice_id, _upsert_notice, save_unread_preview
from community.models import Invite, Member, Realm
from entity.models import Entity
from entity.serializers import EntitySerializer
from entity.utils import get_entity_name
from event.access import event_access
from event.feature import enabled
from event.models import Series
from user.ext_models.mongomodels import Content, DateInfo, Notification, NotificationTarget
from user_service.services import push
from user_service.services.redis import RedisPubSubClient


JOIN_REQUEST = "event_join_request"
MEMBER_JOINED = "event_member_joined"
UPDATED = "event_updated"
REQUEST_DECISION = "event_request_decision"
ADMIN_ACTIVITY = "event_admin_activity"
ADMIN_INBOX = "event_admin_inbox"
INBOX_TYPES = (JOIN_REQUEST, MEMBER_JOINED, UPDATED)
HEADLINES = {JOIN_REQUEST: "Join request", MEMBER_JOINED: "Member joined", UPDATED: "Event updated"}


def _managers(series):
    realm = series.realm
    candidates = {realm.created_by_id}
    if series.access != Series.Access.ONLY_ME:
        candidates.update(Member.objects.filter(
            realm=realm, role__realm=realm, role__is_default=True, role__code__in=("owner", "admin"),
        ).values_list("entity_id", flat=True))
    for actor in Entity.objects.filter(pk__in=candidates):
        try:
            if event_access(series, actor)[1]:
                yield str(actor.pk)
        except Http404:
            continue


def _redirects(route):
    return [{"platform": platform, "type": "event", "route": route}
            for platform in ("web", "android", "ios")]


def _emit(series, recipient, event, *, personal=False):
    RedisPubSubClient.publish_json(f"events_{recipient}", {
        "logType": None, "pod": "podless", "event": event,
        "message": {"status": True, "auth": True, "message": "Event notifications changed", "result": {
            "event_id": str(series.pk), **({"type": ADMIN_ACTIVITY} if personal else {}),
        }},
        "dateTime": datetime.now().astimezone().isoformat(),
    })


def _history(series):
    return Notification.objects(
        toUserID=str(series.realm.entity_id), type__in=INBOX_TYPES, target__supportingID=str(series.pk),
    )


def _inbox(series, recipient):
    return Notification.objects(type=ADMIN_INBOX, toUserID=str(recipient), target__supportingID=str(series.pk))


def _preview_content(count):
    noun = "activity" if count == 1 else "activities"
    return Content(headline="Event activity preview", details=f"{count} new {noun} for your event.")


def _reconcile_preview(series, recipient):
    for preview in Notification.objects(
        type=ADMIN_ACTIVITY, toUserID=str(recipient), target__supportingID=str(series.pk), isRead=False,
    ):
        unread = _inbox(series, recipient).filter(isRead=False, date__date__lte=preview.date.date).count()
        current = Notification.objects(notificationID=preview.notificationID, isRead=False)
        if not unread:
            current.update_one(set__isRead=True)
        elif preview.content.details != _preview_content(unread).details:
            current.update_one(set__content=_preview_content(unread))


def _save_preview(series, recipient):
    def build_preview(count, cutoff):
        return Notification(
            notificationID=f"NTF_event_preview_{uuid.uuid4()}", referenceID=str(series.pk), referenceStatus=True,
            toUserID=recipient, fromUserID=str(series.realm.entity_id), is_anonymous=False, type=ADMIN_ACTIVITY,
            content=_preview_content(count),
            date=DateInfo(date=cutoff), target=NotificationTarget(type="event", supportingID=str(series.pk)),
            redirects=_redirects(f"/events/{series.pk}?tab=notifications"), isRead=False,
        )

    preview = save_unread_preview("event_admin_preview", series.pk, recipient, lambda: _inbox(series, recipient), build_preview)
    if preview is None:
        return
    _reconcile_preview(series, recipient)
    unread = Notification.objects(notificationID=preview.notificationID, isRead=False).first()
    _emit(series, recipient, "notifications" if unread else "notifications_reload", personal=True)


def queue_activity(event_id, kind, reference, actor_id, *, handled_by=None, occurrence_id=None):
    transaction.on_commit(lambda: record_activity(
        event_id, kind, reference, actor_id, handled_by=handled_by, occurrence_id=occurrence_id,
    ), robust=True)


def _active_series(event_id):
    if not enabled():
        return None
    series = Series.objects.select_related("realm__parent").filter(pk=event_id).first()
    if series:
        try:
            lock_active_realm_scopes([series.realm], exclusive_ids=[series.pk])
        except (PermissionDenied, Realm.DoesNotExist):
            return None
        return Series.objects.select_related("realm__parent").filter(pk=event_id).first()
    return None


@transaction.atomic
def record_activity(event_id, kind, reference, actor_id, *, handled_by=None, occurrence_id=None):
    series = _active_series(event_id)
    if series is None or series.access == Series.Access.ONLY_ME:
        return
    request = None
    if kind == JOIN_REQUEST:
        request = Invite.objects.filter(realm_id=event_id, pk=reference, kind="request").first()
        if request is None:
            return
    elif kind == MEMBER_JOINED and not Member.objects.filter(realm_id=event_id, pk=reference, entity_id=actor_id).exists():
        return
    pending = bool(request and request.status == "pending")
    notice = dict(
        referenceID=str(reference), toUserID=str(series.realm.entity_id), fromUserID=str(actor_id),
        is_anonymous=False, type=kind, referenceStatus=not pending, isRead=bool(request and not pending),
        content_headline=HEADLINES[kind], content_details=HEADLINES[kind], target_type="event",
        target_id=str(series.pk), target_anchor=occurrence_id,
    )
    notice_id = _notice_id(notice["referenceID"], notice["toUserID"], kind)
    inserted = []
    manager_ids = list(_managers(series))
    for recipient in manager_ids:
        if recipient in (str(actor_id), str(handled_by)):
            continue
        if _upsert_notice(**{**notice, "type": ADMIN_INBOX, "referenceID": notice_id, "toUserID": recipient}):
            inserted.append(recipient)
    history_inserted = _upsert_notice(**notice)
    if not notice["isRead"]:
        for recipient in inserted:
            _save_preview(series, recipient)
    if history_inserted or inserted:
        for recipient in manager_ids:
            _emit(series, recipient, "event_notifications_changed", personal=True)


def queue_request_settlement(event_id, request_ids):
    if request_ids:
        transaction.on_commit(lambda: settle_join_requests(event_id, request_ids), robust=True)


@transaction.atomic
def notify_request_decision(event_id, request_id):
    series = _active_series(event_id)
    if series is None or series.access == Series.Access.ONLY_ME:
        return
    request = Invite.objects.filter(
        realm_id=series.pk, pk=request_id, kind="request",
        status__in=("accepted", "declined"), target_entity__isnull=False,
    ).select_related("target_entity").first()
    if request is None:
        return
    try:
        event_access(series, request.target_entity)
    except Http404:
        return

    outcome = "approved" if request.status == "accepted" else "declined"
    recipient = str(request.target_entity_id)
    route = f"/events/{series.pk}"
    title = f"Event request {outcome}"
    inserted = _upsert_notice(
        referenceID=str(request.pk), toUserID=recipient, fromUserID=str(series.realm.entity_id),
        is_anonymous=False, type=REQUEST_DECISION, content_headline=title,
        content_details=f"Your request to join {series.title} was {outcome}.",
        target_type="event", target_id=series.pk, redirects=_redirects(route),
    )
    if inserted:
        transaction.on_commit(lambda: _emit(series, recipient, "notifications"), robust=True)
        push.send_activity([recipient], type=REQUEST_DECISION, title=title,
                           body=f"Your event join request was {outcome}.", route=route)


@transaction.atomic
def settle_join_requests(event_id, request_ids):
    series = _active_series(event_id)
    if series is None:
        return
    notices = _history(series).filter(type=JOIN_REQUEST, referenceID__in=list(map(str, request_ids)))
    ids = notices.distinct("notificationID")
    if not ids:
        return
    notices.update(set__referenceStatus=True, set__isRead=True)
    receipts = Notification.objects(type=ADMIN_INBOX, target__supportingID=str(series.pk), referenceID__in=ids)
    recipients = set(receipts.distinct("toUserID"))
    receipts.update(set__referenceStatus=True, set__isRead=True)
    for recipient in _managers(series):
        if recipient in recipients:
            _reconcile_preview(series, recipient)
            _emit(series, recipient, "notifications_reload", personal=True)
        _emit(series, recipient, "event_notifications_changed", personal=True)


def acknowledge_activity(series, viewer, ids):
    valid_ids = _history(series).filter(notificationID__in=ids).distinct("notificationID")
    changed = bool(_inbox(series, viewer.pk).filter(referenceID__in=valid_ids, isRead=False).update(set__isRead=True))
    _reconcile_preview(series, viewer.pk)
    if changed:
        _emit(series, viewer.pk, "notifications_reload", personal=True)
    return changed


def history_page(series, request, page, size):
    history = _history(series)
    total = history.count()
    rows = list(history.order_by("-date__date", "-notificationID").skip((page - 1) * size).limit(size))
    actors = {str(actor.pk): actor for actor in Entity.objects.select_related("users", "realms", "bots").filter(
        pk__in=[row.fromUserID for row in rows],
    )}
    requests = {str(invite.pk): invite.status for invite in Invite.objects.filter(
        realm_id=series.pk, kind="request", pk__in=[row.referenceID for row in rows if row.type == JOIN_REQUEST],
    )}
    results = []
    for row in rows:
        request_status = requests.get(str(row.referenceID)) if row.type == JOIN_REQUEST else None
        actor = actors.get(str(row.fromUserID))
        subject = get_entity_name(actor) if actor else "Someone"
        if row.type == JOIN_REQUEST:
            description = (f"{subject} wants to join the event." if request_status == "pending"
                           else f"{subject}’s join request is {request_status or 'unavailable'}.")
        elif row.type == MEMBER_JOINED:
            description = f"{subject} joined the event."
        else:
            description = f"{subject} updated the event."
        results.append({
            "id": row.notificationID, "type": row.type, "description": description,
            "actor": EntitySerializer(actor).data if actor else None, "is_anonymous": False, "created_at": row.date.date,
            "request_id": row.referenceID if request_status else None, "request_status": request_status,
            "event_id": str(series.pk), "occurrence_id": row.target.anchor if row.target else None,
        })
    url = request.build_absolute_uri()
    return {
        "count": total, "next": replace_query_param(url, "page", page + 1) if page * size < total else None,
        "previous": replace_query_param(url, "page", page - 1) if page > 1 else None,
        "activity_revision": 0, "results": results,
    }
