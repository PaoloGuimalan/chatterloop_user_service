"""Review notices reuse the existing canonical inbox and personal notification rows."""
from django.db.models import Q

from community.access import active_realms
from community.admin_notifications import record_admin_activity, settle_review_notices, _upsert_notice, _publish_event
from community.models import Member, Realm
from entity.services.blocking import get_blocked_account_ids
from entity.utils import get_entity_name


def deliver_review_notices(decision, post, realm, *, first_publication=False):
    author_id = str(post.entity_id)
    is_scene = post.content_type == "scene"
    noun = "Scene" if is_scene else "post"
    subject = "An anonymous member" if post.is_anonymous else get_entity_name(post.entity)
    sender = str(realm.entity_id) if post.is_anonymous else author_id
    if decision.action in ("submit", "edit"):
        record_admin_activity(realm, dict(referenceID=str(decision.pk), toUserID=str(realm.entity_id),
            fromUserID=sender, is_anonymous=post.is_anonymous, type="community_post_pending",
            referenceStatus=False,
            content_headline=f"{noun.capitalize()} awaiting approval", content_details=f"{subject} submitted a {noun} for approval.",
            target_type="community_approvals", target_id=str(realm.pk), target_anchor="posts"), actor_id=author_id)
    if first_publication:
        record_admin_activity(realm, dict(referenceID=str(post.pk), toUserID=str(realm.entity_id),
            fromUserID=sender, is_anonymous=post.is_anonymous, type="community_post_created",
            content_headline=f"New community {noun}", content_details=f"{subject} created a {noun} in the community.",
            target_type="post", target_id=str(post.pk)), actor_id=author_id)
        eligible = (
            Q(entity__users__is_active=True, entity__users__is_verified=True)
            | Q(entity__realms__pk__in=active_realms(Realm.objects.filter(type="page")).values("pk"))
            | Q(entity__bots__is_active=True)
        )
        recipients = Member.objects.filter(
            eligible, realm=realm, entity_id__in=post.tagging.values_list("entity_id", flat=True),
        ).exclude(entity_id__in={post.entity_id, *get_blocked_account_ids(post.entity)}).values_list("entity_id", flat=True)
        tag_headline = "Tagged in a Scene" if is_scene else "Tagged post"
        tag_message = (
            f"{subject} tagged you in a community Scene."
            if is_scene else f"{subject} tagged you in a post in the community."
        )
        for recipient in recipients:
            _upsert_notice(referenceID=str(post.pk), toUserID=str(recipient), fromUserID=sender,
                is_anonymous=post.is_anonymous, type="tag_notification", content_headline=tag_headline,
                content_details=tag_message, target_type="post", target_id=str(post.pk))
            _publish_event(realm, recipient, "notifications", message=tag_message, metadata={
                "post_id": str(post.pk), "is_anonymous": post.is_anonymous,
            })
    if decision.action in ("approve", "reject", "takedown"):
        settle_review_notices(realm, 'post', post.pk, through_version=decision.content_version)
        title = f"Community {noun} decision"
        message = {"approve": f"Your {noun} in the community was approved.",
                   "reject": "Your Scene submission to the community was not approved." if is_scene else "Your submission to the community was not approved.",
                   "takedown": f"Your {noun} in the community was taken down by its administrators."}[decision.action]
        _upsert_notice(referenceID=str(decision.pk), toUserID=author_id, fromUserID=str(realm.entity_id),
            is_anonymous=False, type="community_post_decision", content_headline=title,
            content_details=message, target_type="realm_review", target_id=str(decision.pk))
        _publish_event(realm, author_id, "notifications", metadata={
            'type': 'community_post_decision', 'review_decision_id': str(decision.pk)},
            message=message)
        from user_service.services.push import activity_payload
        from user_service.services.rabbitmq import Queues, RabbitMQClient
        payload = activity_payload([author_id], type='community_post_decision', title=title,
            body=f'Your community {noun} was reviewed.', route=f'/realm-review/{decision.pk}')
        payload['tag'] = f'community-decision-{decision.pk}'
        payload['data']['reviewDecisionID'] = str(decision.pk)
        if not RabbitMQClient.publish(Queues.SEND_PUSH, payload):
            raise RuntimeError('Community decision push could not be queued')
