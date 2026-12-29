import secrets

from django.db import transaction
from django.db.models import Q
from django.utils.timezone import now

from ..models import Connection, Verification
from ..ext_models.mongomodels import Message, Notification, Session
from ..services.connection_counts import lock_connection_accounts, update_connection_counts
from user_service.services.redis import RedisPubSubClient


class DeletionChallenge:
    """
    Short-lived state for the public "delete my account" flow.

    Kept in Redis rather than in the Verification table on purpose. Verification
    rows are the REGISTRATION code, and CodeVerification accepts any unused row
    for a user - so a deletion code stored there could be typed into the
    registration screen and would activate the account instead. Separate storage
    makes the two impossible to confuse, expires by itself, and needs no
    migration.

    Everything here fails CLOSED: no Redis means no code can be issued and no
    token can be redeemed, so an outage blocks deletion rather than allowing an
    unverified one.
    """

    CODE_TTL = 15 * 60
    RESEND_COOLDOWN = 60
    MAX_ATTEMPTS = 5

    # The lookup step answers whether an address is registered and returns the
    # profile behind it, so it is an address checker by design. Capping it per
    # IP keeps that usable for the one person deleting their own account and
    # useless for running a mailing list through it.
    LOOKUP_WINDOW = 60 * 60
    LOOKUP_MAX_PER_IP = 10

    @staticmethod
    def _conn():
        return RedisPubSubClient.get_redis_connection()

    @staticmethod
    def _decode(value):
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    # ── issuing ──────────────────────────────────────────────────────────

    @classmethod
    def can_send(cls, email):
        """One code per address per minute, so this cannot be used to mailbomb."""
        conn = cls._conn()
        if not conn:
            return False
        key = f"chatterloop:acctdel:resend:{email}"
        return conn.set(key, "1", nx=True, ex=cls.RESEND_COOLDOWN) is True

    @classmethod
    def issue_code(cls, email):
        """A fresh code, replacing any outstanding one for this address."""
        conn = cls._conn()
        if not conn:
            return None

        code = "".join(secrets.choice("0123456789") for _ in range(6))
        conn.setex(f"chatterloop:acctdel:code:{email}", cls.CODE_TTL, code)
        conn.delete(f"chatterloop:acctdel:attempts:{email}")
        return code

    # ── verifying ────────────────────────────────────────────────────────

    @classmethod
    def register_attempt(cls, email):
        """
        Counts a guess. False once the code has been tried MAX_ATTEMPTS times,
        which also burns the code - a six-digit secret is only worth anything
        if it cannot be enumerated.
        """
        conn = cls._conn()
        if not conn:
            return False

        key = f"chatterloop:acctdel:attempts:{email}"
        attempts = conn.incr(key)
        if attempts == 1:
            conn.expire(key, cls.CODE_TTL)

        if attempts > cls.MAX_ATTEMPTS:
            conn.delete(f"chatterloop:acctdel:code:{email}")
            return False
        return True

    @classmethod
    def check_code(cls, email, code):
        conn = cls._conn()
        if not conn or not code:
            return False

        stored = cls._decode(conn.get(f"chatterloop:acctdel:code:{email}"))
        if stored is None:
            return False

        # Constant-time: a timing difference on a six-digit code is worth
        # avoiding even though the attempt counter already caps guessing.
        return secrets.compare_digest(stored, str(code))

    @classmethod
    def clear_code(cls, email):
        conn = cls._conn()
        if conn:
            conn.delete(f"chatterloop:acctdel:code:{email}")
            conn.delete(f"chatterloop:acctdel:attempts:{email}")

    # ── lookup throttling ────────────────────────────────────────────────

    @classmethod
    def can_lookup(cls, ip_address):
        """
        LOOKUP_MAX_PER_IP address checks an hour. A person deleting their own
        account needs one; anything enumerating needs thousands.

        Fails OPEN, unlike the rest of this class: Redis being down should not
        stop somebody deleting their account, and the code step behind this is
        what actually protects the deletion.
        """
        conn = cls._conn()
        if not conn or not ip_address:
            return True

        key = f"chatterloop:acctdel:lookup:{ip_address}"
        count = conn.incr(key)
        if count == 1:
            conn.expire(key, cls.LOOKUP_WINDOW)

        return count <= cls.LOOKUP_MAX_PER_IP


def _lock_retiring_contact_accounts(entity, contact_rows):
    def participant_ids():
        return {str(entity.id)} | {
            side
            for pair in contact_rows.values_list("action_by_id", "involved_entity_id")
            for side in pair
        }

    while True:
        # If a new pair appeared while acquiring the locks, roll back this
        # savepoint and acquire the complete set in the same order as put/delete.
        with transaction.atomic():
            expected = participant_ids()
            accounts = lock_connection_accounts(expected)
            if participant_ids().issubset(expected):
                return accounts
            transaction.set_rollback(True)


def delete_account(account):
    """
    Anonymizes the account in place rather than hard-deleting the row.
    Most owned content (Realm.created_by, Post.user, Comment.user, ...)
    uses on_delete=DO_NOTHING, so a hard delete would either violate FK
    constraints or orphan other users' threads/realms. Anonymizing keeps
    the row (and its id) valid for those references while scrubbing the
    identifying information GDPR/CCPA erasure is actually about.
    """
    from community.models import Member, Follow, Invite
    from diary.models import Entry
    from newsfeed.models import (
        Post,
        Comment,
        CommentReaction,
        Reaction,
        PostSave,
        PostTag,
        PostPrivacy,
    )

    from diary.models import Attachment as DiaryAttachment
    from newsfeed.services.media_release import (
        comment_items,
        post_items,
        publish_media_release,
    )
    from entity.services.encryption import retire_account_configurations
    from event.models import Series
    from user.models import Account

    entity = account.entity

    # What the account's files belonged to, gathered BEFORE anything is
    # deleted: afterwards the soft-delete filters no longer match these rows,
    # and diary attachments are gone entirely.
    live_post_ids = list(
        Post.objects.filter(entity=entity, deleted_at__isnull=True).values_list(
            "post_id", flat=True
        )
    )
    live_comment_ids = list(
        Comment.objects.filter(entity=entity, deleted_at__isnull=True).values_list(
            "comment_id", flat=True
        )
    )
    release = post_items(live_post_ids) + comment_items(live_comment_ids)
    for entry_id, url in DiaryAttachment.objects.filter(
        entry__account=account
    ).values_list("entry_id", "url"):
        release.append({"target": {"type": "diary", "id": str(entry_id)}, "urls": [url]})
    old_pictures = [
        u for u in (account.profile, account.coverphoto) if u and u.startswith("http")
    ]
    if old_pictures:
        release.append(
            {"target": {"type": "avatar", "id": str(entity.id)}, "urls": old_pictures}
        )
    for message in Message.objects(sender=str(entity.id), isDeleted=False).only(
        "messageID", "conversationID", "content", "messageType"
    ):
        if str(message.messageType or "") in ("text", "notif", "post", "event") or not isinstance(message.content, str):
            continue
        url = message.content.split("%%%", 1)[0]
        if url.startswith("http"):
            release.append(
                {
                    "target": {"type": "message", "id": message.messageID},
                    "urls": [url],
                    "context": {"conversationID": message.conversationID},
                }
            )

    contact_rows = Connection.objects.filter(Q(action_by=entity) | Q(involved_entity=entity))
    with transaction.atomic():
        # The same existing owner row serializes configuration writes, including
        # first setup. A waiting writer must observe the deactivated account.
        accounts = _lock_retiring_contact_accounts(entity, contact_rows)
        account = accounts.get(str(entity.id))
        if account is None:
            raise Account.DoesNotExist
        retire_account_configurations(account)
        Series.objects.filter(host_entity=entity, realm__parent__isnull=True, canceled_at__isnull=True).update(
            canceled_at=now(), next_reminder_at=None, next_reminder_slot=None,
        )
        Post.objects.filter(entity=entity, deleted_at__isnull=True).update(
            deleted_at=now(), deleted_by=entity
        )
        Comment.objects.filter(entity=entity, deleted_at__isnull=True).update(
            deleted_at=now(), deleted_by=entity
        )
        Reaction.objects.filter(entity=entity).delete()
        # Mirrors the line above, including its known gap: neither decrements
        # the matching PreviewCount / CommentPreviewCount tally, so an erased
        # account leaves its reactions counted. Rare enough to have been lived
        # with on the post side; worth fixing on both together, not one.
        CommentReaction.objects.filter(entity=entity).delete()
        PostSave.objects.filter(entity=entity).delete()
        PostTag.objects.filter(entity=entity).delete()
        PostPrivacy.objects.filter(allowed_entity=entity).delete()

        # Diary entries are private, non-shared content; safe to hard-delete
        # (cascades to Attachment/MapView).
        Entry.objects.filter(account=account).delete()

        Member.objects.filter(entity=entity).delete()
        Follow.objects.filter(follower=entity).delete()
        Invite.objects.filter(target_entity=entity).delete()
        Invite.objects.filter(created_by=entity).delete()

        contact_rows.delete()
        update_connection_counts(accounts.values())

        Verification.objects.filter(user=account).delete()

        anon_suffix = secrets.token_hex(8)
        account.username = f"deleted_{anon_suffix}"
        account.first_name = "Deleted"
        account.middle_name = "N/A"
        account.last_name = "User"
        account.email = f"deleted-{anon_suffix}@chatterloop.invalid"
        account.password = secrets.token_hex(32)
        account.birthdate = None
        account.gender = None
        account.profile = "none"
        account.coverphoto = "none"
        account.is_active = False
        account.save()

    # Mongo isn't part of the Postgres transaction; best-effort cleanup.
    Message.objects(sender=str(entity.id), isDeleted=False).update(set__isDeleted=True)
    Notification.objects(toUserID=str(entity.id)).delete()
    Notification.objects(fromUserID=str(entity.id)).delete()
    Session.objects(entityID=str(entity.id)).delete()

    # The Node server deletes each file unless something live still uses it
    # or its content was reported.
    publish_media_release(release)

    return account
