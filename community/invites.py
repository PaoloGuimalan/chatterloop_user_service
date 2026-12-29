"""
Realm invites: by email, by @handle or picked from search, into a group, a
server (with its channels), a conference, or a page - to join its team or to
follow it.

Invitees are ENTITIES: a person, or a page, whose team answers while switched
into it. A typed @handle is a person's username or a page's slug; a typed email
is a person's sign-up address or, failing that, a page's contact email.

WHO HEARS ABOUT AN INVITE
-------------------------
- Someone with an account (found by username, or by the email they signed up
  with) gets an in-app notification with Accept / Decline, a push, and the
  live "notifications" event.
- An email address is also EMAILED a link to the invite's page - whether or
  not an account uses it, because the person typed an email.
- An email with no account yet waits as a pending invite. Signing up with that
  address (once the address is proven - see claim_pending_invites) turns it
  into the in-app invite above.

WHAT ACCEPTING DOES
-------------------
All of it here, against the shared database - Django and Node never call each
other. Membership of a group or a server is a community_member row, which the
Node messaging side reads live; a server join mirrors Node's own
/s/addnewmembertoserver (the server, every channel under it, and the
realm_membership_changed event to everyone in it). The "maya joined" line in
the chat is the worker's (post_conversation_notice): it also puts the new
member in the conversation's participants, which is what the chat list and
message pushes are keyed on.
"""

import logging
from datetime import datetime

from django.conf import settings
from django.db import transaction
from django.utils.timezone import now

from community.invite_rules import (
    InviteError,
    invite_notification_ux,
    invite_route,
    invite_sentence,
    parse_target,
    resolve_purpose,
)
from community.models import Invite, Member, Realm
from community.access import active_realms, lock_realm_mutation
from entity.models import Entity
from entity.permissions import Permission
from entity.roles import get_default_role, resolve_role, role_tier
from entity.services.follows import accepted_follow_exists, follow_entity
from entity.services.permission_resolver import has_permission
from entity.utils import get_entity_display_username, get_entity_profile_path
from user.models import Account
from user.services.mongohelpers import NotificationService
from user.utils.blocking import is_blocked
from user.utils.external_requests import emailer
from user_service.services import push
from user_service.services.rabbitmq import Queues, RabbitMQClient
from user_service.services.redis import RedisPubSubClient

logger = logging.getLogger(__name__)

INVITE_NOTIFICATION_TYPE = "realm_invite"


# --- who may invite -------------------------------------------------------


def _is_member(entity, realm):
    return Member.objects.filter(entity=entity, realm=realm).exists()


def _member_role(entity, realm):
    member = (
        Member.objects.select_related("role")
        .filter(entity=entity, realm=realm).first()
    )
    return role_tier(member.role) if member else None


def _acts_as_realm(entity, realm):
    """The realm's own entity; former creators do not retain owner authority."""
    return str(entity.id) == str(realm.entity_id)


def assert_can_invite(entity, realm, purpose, role, *, fresh=False):
    """
    Raises InviteError unless `entity` may send this invite.

    Group/server Member templates preserve ordinary invitation access, while
    configured role grants can now revoke it. Administrative role invitations
    retain their additional owner/delegation guard.
    """
    if realm.type == "conference" and realm.parent_id and realm.parent.type == "event":
        raise InviteError("Invite people through the event.", 403)
    if realm.type == "event":
        from event.access import can_manage
        from event.feature import enabled
        from event.models import Series
        event = Series.objects.filter(pk=realm.pk).select_related("realm__parent").first()
        if not enabled() or not event or event.canceled_at or event.access == Series.Access.ONLY_ME or not can_manage(event, entity):
            raise InviteError("You cannot invite people to this event.", 403)
    if realm.type in ("group", "server"):
        if not (_acts_as_realm(entity, realm) or _is_member(entity, realm)):
            raise InviteError("Only members can invite people here", 403)

    if not has_permission(entity, Permission.REALM_INVITE_CREATE, realm=realm, fresh=fresh):
        raise InviteError("You are not allowed to invite people here", 403)

    if purpose == "manage" and role == "admin":
        if not (
            _acts_as_realm(entity, realm) or _member_role(entity, realm) == "owner"
        ):
            raise InviteError("Only the owner can invite another admin", 403)


# --- the target -----------------------------------------------------------


def _page_entity(**lookup):
    """The entity of the active page matching `lookup`, or None."""
    realm = (
        active_realms(Realm.objects.select_related("entity"))
        .filter(type="page", is_active=True, **lookup)
        .first()
    )
    return realm.entity if realm else None


def acting_email(entity, account):
    """
    The address the acting entity answers to: the account's own while acting
    as yourself, the page's contact email while switched into a page. "" when
    there is none.

    An invite sent to an address is the entity's that answers to it - a page
    invited by its contact email is accepted by its team, switched into it,
    not by whoever's personal address that happens not to be.
    """
    if entity is not None and entity.type == "realm":
        realm = Realm.objects.filter(entity=entity).only("email").first()
        return ((realm.email if realm else None) or "").strip().lower()
    return ((account.email if account else None) or "").strip().lower()


def resolve_target(raw_target=None, target_email=None, target_entity_id=None):
    """
    (entity or None, email or None) for whoever is being invited.

    Three ways in: someone picked from contacts or search (target_entity_id),
    what was typed into the box (raw_target: an email or an @handle), or the
    older target_email field. A handle must exist; an email need not.

    A PAGE can be invited every way a person can - picked, by its @slug, or by
    its contact email - and its team answers when switched to it. A bot
    cannot: nobody acts as a bot to accept anything.
    """
    if target_entity_id:
        entity = Entity.objects.filter(id=target_entity_id).first()
        if entity is None:
            raise InviteError("That person couldn't be found", 404)
        if entity.type == "bot":
            raise InviteError("Bots can't accept invites", 400)
        if (
            entity.type == "user"
            and not Account.objects.filter(entity_id=entity.id, is_active=True).exists()
        ):
            raise InviteError("That person couldn't be found", 404)
        return entity, None

    if raw_target is None and target_email:
        raw_target = target_email

    kind, value = parse_target(raw_target)
    if kind == "email":
        # A person's sign-up address first - it is proven - then a page that
        # gives it as its contact email. Neither: the invite waits for the
        # address (claim_pending_invites). The address is emailed either way.
        account = (
            Account.objects.select_related("entity")
            .filter(email__iexact=value, is_active=True)
            .first()
        )
        if account is not None:
            return account.entity, value
        return _page_entity(email__iexact=value), value

    account = (
        Account.objects.select_related("entity")
        .filter(username__iexact=value, is_active=True)
        .first()
    )
    if account is not None:
        return account.entity, None
    # Not a person: a page goes by its slug - its @handle in a mention, and
    # what the invite box's search finds it by.
    page = _page_entity(slug__iexact=value)
    if page is None:
        raise InviteError(f"No one goes by @{value}", 404)
    return page, None


def _assert_not_already_in(target_entity, realm, purpose):
    if purpose == "follow":
        if accepted_follow_exists(target_entity, realm.entity):
            raise InviteError("They already follow this page", 409)
        return
    if _is_member(target_entity, realm) or str(target_entity.id) == str(
        realm.entity_id
    ):
        raise InviteError(
            "They're already on this page's team"
            if purpose == "manage"
            else "They're already a member",
            409,
        )


# --- creating -------------------------------------------------------------


@transaction.atomic
def create_invite(
    realm,
    inviter,
    *,
    raw_target=None,
    target_email=None,
    target_entity_id=None,
    purpose=None,
    role=None,
    role_id=None,
):
    """
    Create (or find) the invite and tell the invitee. Returns (invite, created).

    An invite already pending for the same person, realm and purpose is
    returned as it is rather than sent again - repeating it would only stack
    notifications, and each would carry its own token.
    """
    from community.invite_review import invitation_status, deliver_invitation, notify_invite_review_activity
    from community.models import Approvals
    from community.role_policy import assert_can_delegate_role
    target_entity, email = resolve_target(raw_target, target_email, target_entity_id)
    realm = lock_realm_mutation(realm, inviter, target_entity)
    if not realm.is_active:
        raise InviteError("This realm is not available", 404)
    selected_role = None
    # Join/follow invites intentionally carry no role.
    if isinstance(purpose, str) and purpose.strip().lower() == "manage":
        try:
            selected_role = resolve_role(
                role, role_id=role_id, realm=realm,
            )
        except ValueError as exc:
            raise InviteError(str(exc)) from exc
    custom = selected_role is not None and selected_role.realm_id == realm.pk
    purpose, role_name = resolve_purpose(realm.type, purpose,
        (selected_role.code if custom else role_tier(selected_role)) if selected_role else None,
        allow_custom_role=custom)
    assert_can_invite(inviter, realm, purpose, role_name, fresh=True)
    if selected_role is not None:
        assert_can_delegate_role(inviter, realm, None, selected_role)
    initial_status = invitation_status(inviter, realm)

    if target_entity is not None:
        if realm.type == "event":
            from event.access import check_host_access
            if not check_host_access(realm.event_series, target_entity):
                raise InviteError("This person cannot access the event host.", 403)
        if Realm.objects.filter(entity=target_entity, type="community").exists():
            raise InviteError("Communities cannot join or manage other realms", 400)
        if str(target_entity.id) == str(inviter.id):
            raise InviteError("You can't invite yourself")
        if is_blocked(inviter, target_entity):
            raise InviteError("You can't invite this person", 403)
        _assert_not_already_in(target_entity, realm, purpose)

    pending = Invite.objects.filter(
        realm=realm, kind="invite", status__in=["pending", "for_approval"], purpose=purpose
    )
    pending = (
        pending.filter(target_entity=target_entity)
        if target_entity is not None
        else pending.filter(target_email=email)
    )
    existing = pending.order_by("-created_at").first()
    if existing:
        if (existing.purpose == 'manage' and realm.type == 'page'
                and str(existing.created_by_id) == str(realm.entity_id)):
            raise InviteError('Revoke and reissue this invitation from an authorized personal account.', 409)
        if existing.role_id != (selected_role.pk if selected_role else None):
            raise InviteError(
                "A pending invite already assigns a different role; revoke it first", 409,
            )
        return existing, False

    with transaction.atomic():
        invite = Invite.objects.create(
            realm=realm,
            kind="invite",
            status=initial_status,
            purpose=purpose,
            role=selected_role,
            # Only what was TYPED is stored as the email: a username invite
            # must not hand the inviter the invitee's address in the reply.
            target_email=email,
            target_entity=target_entity,
            created_by=inviter,
        )

        if initial_status == "for_approval":
            decision = Approvals.objects.create(realm=realm, actor=inviter, target_kind="invite",
                target_id=str(invite.pk), action="submit", previous_state={}, new_state={"status": initial_status},
                delivery_state={"status": "pending"})
            transaction.on_commit(lambda: notify_invite_review_activity(str(decision.pk)), robust=True)
        else:
            transaction.on_commit(lambda: deliver_invitation(str(invite.pk)), robust=True)

    return invite, True


def invite_link(invite):
    base = getattr(settings, "FRONTEND_URL", "https://chatterloop.app").rstrip("/")
    realm = invite.realm
    return f"{base}{invite_route(invite.invite_token, realm.type, realm.slug)}"


def email_invite(invite, inviter_name, to_email, *, publisher=None):
    """The emailed link - to the invite's page, which handles signing in."""
    if invite.status != "pending":
        return
    realm = invite.realm
    subject = f"{inviter_name} invited you on Chatterloop"
    body = invite_sentence(inviter_name, realm.name, realm.type, invite.purpose,
        invite.role.name if invite.role_id else None) + "\n\nOpen the invite to accept it:\n" + invite_link(invite)
    if publisher is not None:
        return publisher(Queues.SEND_EMAIL, {"to": [to_email], "from": settings.EMAIL_VERIFY_USER,
            "subject": subject, "body": body})
    return emailer.send_realm_invite_email(
        to_email=to_email,
        realm_name=realm.name,
        invite_link=invite_link(invite),
        inviter_name=inviter_name,
        subject=subject,
        body=body,
    )


def notify_invitee(invite, inviter_name=None, *, publisher=None):
    """
    The in-app half: a notification carrying Accept / Decline, a push, and the
    live event that makes an open client refetch. Best-effort - the invite is
    already saved, and a Mongo or broker hiccup must not undo it.
    """
    if invite.status != "pending":
        return
    target = invite.target_entity
    if target is None:
        return
    realm = invite.realm
    inviter_name = inviter_name or get_entity_display_username(invite.created_by)
    details = invite_sentence(
        inviter_name, realm.name, realm.type, invite.purpose,
                invite.role.name if invite.role_id else None
    )
    redirects, actions = invite_notification_ux(
        invite.invite_token, realm.type, realm.slug
    )

    try:
        writer = NotificationService().add_notification
        if publisher is not None:
            from community.admin_notifications import _upsert_notice
            writer = lambda **fields: _upsert_notice(is_anonymous=False, **fields)
        writer(
            referenceID=str(invite.id),
            # False = still open, which is what keeps the buttons up; it flips
            # when the invite is answered (settle_invite_notifications).
            referenceStatus=False,
            # str(): an entity created in this same request - a Google sign-up
            # claiming its invites - still holds a uuid.UUID, which the
            # StringField refuses outright.
            toUserID=str(target.id),
            fromUserID=str(invite.created_by_id),
            content_headline="Invite",
            content_details=details,
            type=INVITE_NOTIFICATION_TYPE,
            isRead=False,
            target_type="invite",
            target_id=invite.invite_token,
            redirects=redirects,
            actions=actions,
        )
        RedisPubSubClient.publish_json(
            f"events_{target.id}",
            {
                "logType": None,
                "pod": "podless",
                "event": "notifications",
                "message": {
                    "status": True,
                    "auth": True,
                    "message": details,
                    "result": "",
                },
                "dateTime": datetime.now().isoformat(),
            },
        )
    except Exception:
        logger.exception("Failed to write the invite notification")
        if publisher is not None:
            raise

    try:
        fields = dict(type=INVITE_NOTIFICATION_TYPE, title=realm.name, body=details,
                      route=invite_route(invite.invite_token, platform="android"))
        if publisher is None:
            push.send_activity([str(target.id)], **fields)
        else:
            payload = push.activity_payload([str(target.id)], **fields)
            payload["tag"] = f"realm-invite-{invite.pk}"
            if not publisher(Queues.SEND_PUSH, payload):
                raise RuntimeError("Invitation push was not accepted by the broker")
    except Exception:
        logger.exception("Failed to queue the invite push")
        if publisher is not None:
            raise


def settle_invite_notifications(invite):
    """Drop the buttons from the invite's notification once it is answered."""
    try:
        NotificationService().settle_with_stored_actions(
            str(invite.id), INVITE_NOTIFICATION_TYPE
        )
    except Exception:
        logger.exception("Failed to settle the invite notification")


def claim_pending_invites(account):
    """
    Email invites waiting for this address become in-app invites.

    Called only once the address is PROVEN - a Google sign-up, or the
    verification code. Claiming at registration would let anyone sign up with
    someone else's address and read what they had been invited to.
    """
    if account is None or not account.email or account.entity_id is None:
        return 0
    from rest_framework.exceptions import APIException
    from community.invite_review import deliver_invitation, validate_inviter
    waiting = list(Invite.objects.filter(kind="invite", status="pending",
        target_email__iexact=account.email, target_entity__isnull=True).values_list("pk", "realm_id"))
    claimed = 0
    for invite_id, realm_id in waiting:
        try:
            with transaction.atomic():
                realm = Realm.objects.select_for_update().get(pk=realm_id)
                invite = Invite.objects.select_for_update(of=("self",)).select_related("role", "created_by").filter(
                    pk=invite_id, status="pending", target_entity__isnull=True).first()
                if invite is None or not realm.is_active:
                    continue
                invite.realm = realm
                validate_inviter(invite)
                if is_blocked(invite.created_by, account.entity):
                    continue
                invite.target_entity = account.entity
                invite.save(update_fields=["target_entity"])
                transaction.on_commit(lambda key=invite.pk: deliver_invitation(str(key)), robust=True)
                claimed += 1
        except (InviteError, APIException, ValueError):
            # A stale invitation must never prevent signup/verification.
            continue
    return claimed


# --- accepting ------------------------------------------------------------


def _publish(entity_id, event, result):
    try:
        RedisPubSubClient.publish_json(
            f"events_{entity_id}",
            {
                "logType": None,
                "pod": "podless",
                "event": event,
                "message": {"status": True, "auth": True, "result": result},
                "dateTime": datetime.now().isoformat(),
            },
        )
    except Exception:
        logger.exception("Failed to publish %s", event)


def _add_member(entity, realm, added_by, role=None, *, handled_by=None):
    assigned_role = role
    if role is None:
        role = get_default_role("member", realm=realm)
    member, created = Member.objects.select_for_update().get_or_create(
        entity=entity,
        realm=realm,
        defaults={"added_by": added_by, "role": role, "date_joined": now()},
    )
    if not created and assigned_role is not None and member.role_id != assigned_role.pk:
        if role_tier(member.role) in ("owner", "admin"):
            raise InviteError("This invite cannot replace an existing owner or admin role", 409)
        member.role = assigned_role
        member.save(update_fields=["role"])
    if created and realm.type == "community":
        from community.admin_notifications import notify_member_joined

        transaction.on_commit(lambda: notify_member_joined(str(member.pk)))
    if created and realm.type == "event":
        from event.notifications import MEMBER_JOINED, queue_activity

        queue_activity(realm.pk, MEMBER_JOINED, member.pk, entity.pk, handled_by=handled_by)
    return created


def post_joined_notice(conversation_id, entity):
    """
    "maya joined" in a conversation, written by the worker once this commits -
    the same line, and the same handle, Node writes when somebody joins on
    their own.
    """
    RabbitMQClient.publish_on_commit(
        Queues.POST_CONVERSATION_NOTICE,
        {
            "conversation_id": conversation_id,
            "actor_entity_id": str(entity.id),
            "text": f"{get_entity_profile_path(entity)} joined",
            "push": True,
        },
    )


def accept_side_effects(invite, entity, *, handled_by=None):
    """
    What accepting an INVITE does, by purpose and realm type. Runs inside the
    caller's transaction; the live events go out on commit.
    """
    realm = invite.realm
    added_by = invite.created_by

    if invite.purpose == "follow":
        from community.views import FollowRealmView

        created, is_pending = follow_entity(entity, realm.entity)
        if created:
            transaction.on_commit(
                lambda: FollowRealmView._notify_new_follower(
                    entity, realm.entity, is_pending
                )
            )
        return

    if invite.purpose == "manage":
        if invite.role_id is None or role_tier(invite.role) == "owner" or invite.role.realm_id not in (None, realm.pk):
            raise InviteError("This management invite has no valid role")
        _add_member(entity, realm, added_by, role=invite.role, handled_by=handled_by)
        return

    joined = _add_member(entity, realm, added_by, handled_by=handled_by)

    if realm.type == "group" and joined:
        post_joined_notice(realm.realm_id, entity)

    if realm.type == "server":
        # The server and every PUBLIC channel under it, as Node's server join
        # does (GetServerChannels(serverID, false)) - a private channel takes
        # its members one by one. The line goes in the text channels only; a
        # voice room has no chat.
        channels = Realm.objects.filter(
            parent=realm,
            is_active=True,
            is_private=False,
            type__in=("channel", "voice"),
        )
        for channel in channels:
            if _add_member(entity, channel, added_by) and channel.type == "channel":
                post_joined_notice(channel.realm_id, entity)

    if realm.type in ("server", "group"):
        member_ids = set(
            Member.objects.filter(realm=realm).values_list("entity_id", flat=True)
        )
        member_ids.add(str(entity.id))
        result = {
            "realm_id": realm.realm_id,
            "type": realm.type,
            "action": "joined",
            "entity_ids": [str(entity.id)],
        }
        transaction.on_commit(
            lambda: [
                _publish(member_id, "realm_membership_changed", result)
                for member_id in member_ids
            ]
        )
