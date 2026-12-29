from django.db import transaction

from event.models import Series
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
        if series.announcement_status != Series.Announcement.PUBLISHED:
            series.announcement_status = Series.Announcement.PENDING
            series.save(update_fields=["announcement_status"])
            enqueue_announcement(series.pk)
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
    if created or post.deleted_at or post.privacy_status != audience:
        series.announcement_status = Series.Announcement.PENDING
        enqueue_announcement(series.pk)
    series.announcement_reference = post.pk
    series.save(update_fields=["announcement_status", "announcement_reference", "announcement_audience"])


def enqueue_announcement(series_id):
    transaction.on_commit(lambda: publish_announcement(series_id), robust=True)


@transaction.atomic
def publish_announcement(series_id):
    from community.access import effective_realm_access

    series = Series.objects.select_for_update(of=("self",), skip_locked=True).select_related("realm__parent").filter(
        pk=series_id, announcement_status=Series.Announcement.PENDING).first()
    if not series:
        return False
    if not effective_realm_access(series.realm).allowed:
        return False
    if series.realm.parent and series.realm.parent.type == "group":
        if series.canceled_at:
            return False
        return RabbitMQClient.publish(Queues.POST_CONVERSATION_NOTICE, {
            "conversation_id": series.realm.parent_id, "actor_entity_id": series.realm.created_by_id,
            "event_id": series.pk, "text": "An event was created.", "push": True,
        })
    post = Post.objects.filter(pk=series.announcement_reference, content_type="event", deleted_at__isnull=True).first()
    if not post or not RabbitMQClient.publish(Queues.BULK_FANOUT_TO_CACHE, {
        "current_entity_id": str(post.entity_id), "post_data": {"id": str(post.pk), "author_id": str(post.entity_id)},
        "type": "fanout", "notify_event": True,
    }):
        return False
    series.announcement_status = Series.Announcement.PUBLISHED
    series.save(update_fields=["announcement_status"])
    return True
