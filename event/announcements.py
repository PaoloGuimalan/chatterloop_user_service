from django.db import transaction
from django.utils import timezone

from event.models import Series
from event.presentation import event_host, is_rescheduled, realm_identity
from newsfeed.models import Post, PostTag
from user_service.services.rabbitmq import Queues, RabbitMQClient


def set_announcement(series):
    parent = series.realm.parent
    posts = Post.objects.filter(post_id=f"event-{series.pk}", content_type="event")
    if series.access == Series.Access.ONLY_ME:
        posts.filter(deleted_at__isnull=True).update(deleted_at=series.updated_at)
        series.announcement_status = Series.Announcement.NONE
        series.save(update_fields=["announcement_status"])
        return
    if parent and parent.type == "group":
        refresh_group_announcement(series)
        return
    community = parent and parent.type == "community"
    if not (community or series.announcement_audience):
        posts.filter(deleted_at__isnull=True).update(deleted_at=series.updated_at)
        series.announcement_status = Series.Announcement.NONE
        series.save(update_fields=["announcement_status"])
        return
    from user.models import Account
    audience = "public" if community else series.announcement_audience
    if not parent and Account.objects.filter(entity=series.host_entity, is_private=True).exists():
        audience = "connections"
    series.announcement_audience = audience
    post, created = Post.objects.get_or_create(post_id=f"event-{series.pk}", defaults=dict(
        entity=series.host_entity, content_type="event", file_type="text", privacy_status=audience,
        is_tagged=bool(community), details={"event_id": series.pk},
    ))
    if not created and (post.deleted_at or post.privacy_status != audience):
        posts.update(deleted_at=None, privacy_status=audience)
    if community:
        PostTag.objects.get_or_create(post=post, entity=parent.entity)
    changed = created or bool(post.deleted_at) or post.privacy_status != audience
    if changed:
        series.announcement_status = Series.Announcement.PENDING
    series.announcement_reference = post.pk
    series.save(update_fields=["announcement_status", "announcement_reference", "announcement_audience"])
    if changed:
        enqueue_announcement(series.pk)


def enqueue_announcement(series_id):
    transaction.on_commit(lambda: publish_announcement(series_id), robust=True)


def refresh_group_announcement(series):
    if not series.realm.parent or series.realm.parent.type != "group":
        return
    series.announcement_status = Series.Announcement.PENDING
    series.save(update_fields=["announcement_status"])
    enqueue_announcement(series.pk)


def group_event_snapshot(series, occurrence, at):
    override = occurrence.override
    public = series.access == Series.Access.PUBLIC
    status = ("canceled" if series.canceled_at or occurrence.canceled else "ended" if at >= occurrence.ends_at
              else "live" if at >= occurrence.starts_at else "upcoming")
    active = status in ("upcoming", "live")
    return {
        "id": str(series.pk), "occurrence_id": occurrence.slot.isoformat(),
        "title": override.title_override if override and override.title_override is not None else series.title,
        "description": None, "access": series.access, "status": status,
        "starts_at": occurrence.starts_at.isoformat(), "ends_at": occurrence.ends_at.isoformat(),
        "time_zone": occurrence.time_zone, "is_rescheduled": is_rescheduled(series, occurrence),
        "repeat_frequency": series.repeat_frequency, "repeat_weekdays": series.repeat_weekdays,
        "meeting_format": series.meeting_format, "host": event_host(series), "venue": None,
        "group": realm_identity(series.realm.parent),
        "joined": False, "can_manage": False, "attendance": "none", "invite_id": None,
        "can_join": active and public, "can_request": active and series.access == Series.Access.PRIVATE,
    }


@transaction.atomic
def publish_announcement(series_id):
    from community.access import effective_realm_access
    from event.feature import enabled
    from event.views import slot_data

    if not enabled():
        return False
    series = Series.objects.select_for_update(of=("self",), skip_locked=True).select_related("realm__parent").filter(
        pk=series_id, announcement_status=Series.Announcement.PENDING).first()
    if not series:
        return False
    if not effective_realm_access(series.realm).allowed:
        return False
    if series.realm.parent and series.realm.parent.type == "group":
        return RabbitMQClient.publish(Queues.POST_CONVERSATION_NOTICE, {
            "conversation_id": series.realm.parent_id, "actor_entity_id": series.realm.created_by_id,
            "event_id": series.pk, "text": "An event was created.", "push": True,
            "event_version": series.updated_at.isoformat(),
            "event": group_event_snapshot(series, slot_data(series), timezone.now()),
        })
    post = Post.objects.filter(pk=series.announcement_reference, content_type="event", deleted_at__isnull=True).first()
    if not post or not RabbitMQClient.publish(Queues.BULK_FANOUT_TO_CACHE, {
        "current_entity_id": str(post.entity_id), "post_data": {"id": str(post.pk), "author_id": str(post.entity_id)},
        "type": "fanout", "notify_event": bool(series.realm.parent_id),
        "include_event_connections": series.realm.parent_id is None,
    }):
        return False
    series.announcement_status = Series.Announcement.PUBLISHED
    series.save(update_fields=["announcement_status"])
    return True
