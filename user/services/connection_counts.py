from django.db.models import Case, Count, F, Q, When

from entity.models import Connection, Follow
from entity.utils import entity_side_is_visible
from user.models import Account


def lock_connection_accounts(entity_ids):
    """Serialize updates to any affected account total in a consistent order."""
    accounts = (
        Account.objects.select_for_update()
        .filter(entity_id__in=entity_ids)
        .order_by("entity_id")
    )
    return {account.entity_id: account for account in accounts}


def _accepted_connections_with_counterpart(entity_id):
    return (
        Connection.objects.filter(
            Q(action_by_id=entity_id) | Q(involved_entity_id=entity_id),
            status=True,
            type="single",
        )
        .exclude(action_by_id=F("involved_entity_id"))
        .annotate(
            counterpart_id=Case(
                When(action_by_id=entity_id, then=F("involved_entity_id")),
                default=F("action_by_id"),
            )
        )
    )


def update_connection_counts(accounts):
    """Refresh locked accounts from the accepted, distinct counterparties."""
    changed = []
    for account in accounts:
        total = _accepted_connections_with_counterpart(account.entity_id).aggregate(
            total=Count("counterpart_id", distinct=True)
        )["total"]
        if account.connection_count != total:
            account.connection_count = total
            changed.append(account)
    Account.objects.bulk_update(changed, ["connection_count"])


def get_profile_connection_stats(account, viewer_entity, *, is_owner):
    """Build counts for a signed-in viewer who can access this profile."""
    follower_count = (
        Follow.objects.filter(
            entity_side_is_visible("follower"),
            followee_id=account.entity_id,
            status=True,
        )
        .exclude(follower_id=account.entity_id)
        .count()
    )

    mutual_count = None
    if not is_owner:
        visible_sides = (
            entity_side_is_visible("action_by"),
            entity_side_is_visible("involved_entity"),
        )
        profile_contacts = (
            _accepted_connections_with_counterpart(account.entity_id)
            .filter(*visible_sides)
            .order_by()
            .values("counterpart_id")
        )
        viewer_contacts = (
            _accepted_connections_with_counterpart(viewer_entity.id)
            .filter(*visible_sides)
            .order_by()
            .values("counterpart_id")
        )
        # INTERSECT counts each shared contact once, including mirrored rows.
        mutual_count = profile_contacts.intersection(viewer_contacts).count()

    return {
        "connectionCount": account.connection_count,
        "followerCount": follower_count,
        "mutualConnectionCount": mutual_count,
    }
