import uuid
import random
from datetime import timedelta
from django.db import models
from django.db.models import Q, functions
from django.utils.timezone import now
from user.models import Account
from community.models import Realm
from entity.models import Entity
from interests.models import Interest

from cassandra.cqlengine import columns
from django_cassandra_engine.models import DjangoCassandraModel


def generate_random_digit(digit):
    if digit < 1:
        raise ValueError("digit must be at least 1")
    start = 10 ** (digit - 1)
    end = 10**digit - 1
    return str(random.randint(start, end))


def generate_post_id():
    return generate_random_digit(25)


class PostKind(models.TextChoices):
    """
    What a newsfeed_post row IS, stored in Post.on_feed.

    One table for all three so moments and thoughts inherit everything a post
    already has - privacy, tagging, references, reactions, scoring, moderation,
    reporting, deletion and data export - instead of re-implementing each.

    Which kinds a given read path returns is NOT decided here: every reader
    goes through a kind list in newsfeed/services/post_kinds.py, so wiring
    moments into (say) the feed is appending to one list.
    """

    FEED = "feed", "Feed"
    MOMENT = "moment", "Moment"  # 24h media, one per row
    THOUGHT = "thought", "Thought"  # 24h text note, one live per entity


# How long a moment or thought stays live. Feed posts never expire.
EPHEMERAL_LIFETIME = timedelta(hours=24)

# A thought's optional mood - the chip under its text. Stored in
# Post.details["mood"]. Node mirror: server/reusables/models/posts.js
# THOUGHT_MOODS; the clients carry the icon for each.
THOUGHT_MOODS = (
    "chilling",
    "busy",
    "focused",
    "traveling",
    "celebrating",
    "resting",
    "hungry",
)

# Longest text a thought may hold, counted in code points (len() of a str),
# and the longest caption a moment may carry. Node mirrors both.
THOUGHT_MAX_LENGTH = 60
MOMENT_CAPTION_MAX_LENGTH = 120


def allows_replies(post):
    """
    Whether a moment/thought takes replies and reactions. The author's
    "Allow replies & reactions" toggle, stored as details["allow_replies"];
    anything that never set it (every feed post, every older row) allows them.
    """
    return (post.details or {}).get("allow_replies", True) is not False


class Post(models.Model):
    approval = models.PositiveSmallIntegerField(default=1, db_default=1,
        choices=[(0, "Pending"), (1, "Approved"), (2, "Unapproved")])
    is_anonymous = models.BooleanField(default=False)
    # "connections" is the audience a private profile writes with: visible
    # to the author's accepted contacts, nobody else. It is a distinct
    # level from "private" (author only) and from "custom" (an explicit
    # allow-list in PostPrivacy) - see newsfeed/services/post_visibility.py,
    # which is the single place these are turned into a queryset filter.
    PRIVACY_STATUS_CHOICES = [
        ("public", "Public"),
        ("connections", "Connections"),
        ("private", "Private"),
        ("custom", "Custom"),
    ]

    post_id = models.CharField(
        max_length=150,
        default=generate_post_id,
        unique=True,
        blank=True,
        primary_key=True,
    )

    entity = models.ForeignKey(Entity, on_delete=models.CASCADE, related_name="posts")
    is_shared = models.BooleanField(default=False)
    file_type = models.CharField(max_length=50)
    caption = models.TextField(blank=True, null=True)
    content_type = models.CharField(max_length=50)
    is_tagged = models.BooleanField(default=False)
    privacy_status = models.CharField(
        max_length=50, choices=PRIVACY_STATUS_CHOICES, default="public"
    )
    is_sponsored = models.BooleanField(default=False)
    is_live = models.BooleanField(default=False)
    is_archived = models.BooleanField(default=False)
    on_feed = models.CharField(
        max_length=50, choices=PostKind.choices, default=PostKind.FEED
    )
    # NULL for feed posts, date_posted + EPHEMERAL_LIFETIME for moments and
    # thoughts. Expiry is only ever a READ filter (expires_at > now()) - nothing
    # deletes or flips anything when it passes, so there is no job to keep in
    # sync, and the author's archive can still list expired moments.
    expires_at = models.DateTimeField(null=True, blank=True, default=None)
    # Kind-specific settings that are not worth a column each:
    #   thought  {"mood": <THOUGHT_MOODS>}
    #   moment   {"allow_replies": bool}
    # NULL on every feed post and every row written before this existed -
    # readers treat NULL as {}. Nullable on purpose: Node inserts posts too,
    # and a NOT NULL column would fail any insert that does not name it.
    details = models.JSONField(null=True, blank=True, default=None)
    date_posted = models.DateTimeField(default=now)
    updated_at = models.DateTimeField(null=True, blank=True, default=None)
    from_system = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True, default=None)
    deleted_by = models.ForeignKey(
        Entity,
        null=True,
        blank=True,
        default=None,
        on_delete=models.DO_NOTHING,
        related_name="post_deleted_by",
    )
    interests = models.ManyToManyField(
        Interest, through="interests.PostInterestLink", blank=True, related_name="posts"
    )
    map_place = models.ForeignKey(
        "maps.Place", null=True, blank=True, on_delete=models.PROTECT, related_name="posts",
    )
    map_latitude = models.FloatField(null=True, blank=True)
    map_longitude = models.FloatField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(approval__in=[0, 1, 2]), name="post_approval_valid"),
            models.CheckConstraint(
                condition=Q(map_latitude__isnull=True, map_longitude__isnull=True)
                | Q(map_place__isnull=True, map_latitude__isnull=False, map_longitude__isnull=False,
                    map_latitude__range=(-90, 90), map_longitude__range=(-180, 180)),
                name="post_valid_map_location",
            ),
        ]
        indexes = [
            models.Index(fields=["map_latitude", "map_longitude"], name="post_map_coordinates_idx",
                         condition=Q(map_latitude__isnull=False)),
            models.Index(fields=["approval", "date_posted"], name="post_pending_approval_idx", condition=~Q(approval=1)),
            # Serves "which of these entities have a live moment/thought" (the
            # tray, the contacts thought lookup) and the author's moment
            # archive. Partial: feed posts are the overwhelming majority and
            # none of these reads ever wants them.
            models.Index(
                fields=["entity", "on_feed", "expires_at"],
                name="newsfeed_post_ephemeral_idx",
                condition=~Q(on_feed=PostKind.FEED),
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            self.updated_at = now()

        super().save(*args, **kwargs)

    @property
    def is_edited(self):
        return self.updated_at is not None


class PostTag(models.Model):
    post_tag_id = models.CharField(
        max_length=150, default=uuid.uuid4, unique=True, primary_key=True
    )
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="tagging")
    entity = models.ForeignKey(
        Entity,
        null=False,
        on_delete=models.DO_NOTHING,
    )


class PostPrivacy(models.Model):
    privacy_id = models.CharField(
        max_length=150, default=uuid.uuid4, unique=True, primary_key=True
    )
    post = models.ForeignKey(
        Post, on_delete=models.CASCADE, related_name="privacy_users"
    )
    allowed_entity = models.ForeignKey(
        Entity,
        null=False,
        on_delete=models.DO_NOTHING,
    )


class PostReference(models.Model):
    reference_id = models.CharField(
        max_length=150, default=uuid.uuid4, unique=True, primary_key=True
    )
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="references")
    reference = models.TextField()
    caption = models.TextField(blank=True, null=True)
    reference_media_type = models.CharField(max_length=50)
    reference_name = models.TextField(blank=True, null=True)
    date_posted = models.DateTimeField(db_default=functions.Now())
    updated_at = models.DateTimeField(null=True, blank=True, default=None)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            self.updated_at = now()

        super().save(*args, **kwargs)

    @property
    def is_edited(self):
        return self.updated_at is not None


class Emoji(models.Model):
    emoji_id = models.CharField(max_length=40, default=uuid.uuid4, primary_key=True)
    emoji_title = models.CharField(max_length=20, null=False, default="none")
    emoji_content = models.CharField(max_length=20, null=False)
    emoji_tags = models.CharField(max_length=1000, null=False)
    emoji_theme = models.CharField(null=False, default="#7d7d7d")
    priority = models.IntegerField(default=0)
    animated_preview = models.CharField(default=None, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(Account, on_delete=models.DO_NOTHING)
    deleted_at = models.DateTimeField(blank=True, null=True)


class Reaction(models.Model):
    is_anonymous = models.BooleanField(default=False)
    reaction_id = models.CharField(max_length=40, default=uuid.uuid4, primary_key=True)
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="reactions")
    entity = models.ForeignKey(Entity, on_delete=models.DO_NOTHING)
    emoji = models.ForeignKey(Emoji, on_delete=models.DO_NOTHING, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("post", "entity")


class Comment(models.Model):
    is_anonymous = models.BooleanField(default=False)
    comment_id = models.CharField(max_length=40, default=uuid.uuid4, primary_key=True)
    parent_comment = models.ForeignKey(
        "self",
        on_delete=models.DO_NOTHING,
        null=True,
        blank=True,
        related_name="replies",
    )
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="comments")
    text = models.TextField(blank=True, null=True)
    attachment = models.TextField(null=True, blank=True)
    entity = models.ForeignKey(Entity, on_delete=models.DO_NOTHING)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(blank=True, null=True, default=None)
    deleted_by = models.ForeignKey(
        Entity,
        on_delete=models.DO_NOTHING,
        related_name="deleted_by_account",
        blank=True,
        null=True,
    )
    deleted_at = models.DateTimeField(blank=True, null=True)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            self.updated_at = now()

        super().save(*args, **kwargs)

    @property
    def is_edited(self):
        return self.updated_at is not None


class CommentReaction(models.Model):
    """
    A reaction on a COMMENT - the Reaction model above, one level down.

    Deliberately a separate table rather than a nullable `comment` column on
    Reaction: that would make Reaction's unique_together meaningless (a row
    would need to be unique per post OR per comment, which one constraint
    cannot express) and every existing post-reaction query would have to start
    filtering `comment__isnull=True`.
    """

    is_anonymous = models.BooleanField(default=False)
    reaction_id = models.CharField(max_length=40, default=uuid.uuid4, primary_key=True)
    comment = models.ForeignKey(
        Comment, on_delete=models.CASCADE, related_name="reactions"
    )
    entity = models.ForeignKey(Entity, on_delete=models.DO_NOTHING)
    emoji = models.ForeignKey(Emoji, on_delete=models.DO_NOTHING, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # One reaction per entity per comment - changing your mind updates the
        # row's emoji rather than adding a second (see CommentReactionsView.put).
        unique_together = ("comment", "entity")


class CommentPreviewCount(models.Model):
    """
    Per-emoji tally for a comment, the CommentReaction counterpart of
    PreviewCount.

    Created ON DEMAND by the reaction endpoints, never pre-seeded: a missing
    row and a count=0 row mean the same thing to every reader, and seeding
    would make this table comments x emojis. See newsfeed/signals.py for the
    longer version of why the post-side seeding was removed.
    """

    preview_id = models.CharField(max_length=40, default=uuid.uuid4, primary_key=True)
    comment = models.ForeignKey(
        Comment, on_delete=models.CASCADE, related_name="preview"
    )
    emoji = models.ForeignKey(Emoji, on_delete=models.CASCADE, null=True)
    count = models.IntegerField(default=0)

    class Meta:
        constraints = [
            # What lets get_or_create resolve a concurrent first-reaction race
            # instead of splitting the tally across two rows.
            models.UniqueConstraint(
                fields=["comment", "emoji"],
                name="unique_comment_preview_count_per_emoji",
            )
        ]


class PreviewCount(models.Model):
    preview_id = models.CharField(max_length=40, default=uuid.uuid4, primary_key=True)
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="preview")
    emoji = models.ForeignKey(Emoji, on_delete=models.CASCADE, null=True)
    count = models.IntegerField(null=False)

    class Meta:
        constraints = [
            # Rows are created on demand by the reaction endpoints now (see
            # newsfeed/signals.py for why the pre-seeding went away), so two
            # simultaneous first-reactions with the same emoji would otherwise
            # race into two rows and split the count. This is also what lets
            # get_or_create resolve that race instead of double-counting.
            models.UniqueConstraint(
                fields=["post", "emoji"], name="unique_preview_count_per_post_emoji"
            )
        ]


class CountType(models.TextChoices):
    COMMENT_CHOICE = "comment", "Comment"
    SHARE_CHOICE = "share", "Share"


class ActivityCount(models.Model):
    count_id = models.CharField(max_length=40, default=uuid.uuid4, primary_key=True)
    post = models.ForeignKey(
        Post, on_delete=models.CASCADE, related_name="activity_counts"
    )
    count_type = models.CharField(choices=CountType.choices)
    count = models.IntegerField(default=0)

    class Meta:
        unique_together = ("post", "count_type")


class PostScore(models.Model):
    post = models.OneToOneField(Post, on_delete=models.CASCADE, related_name="score")
    affinity_score = models.FloatField(default=1.0)
    content_type_weight = models.FloatField(default=1.0)
    recent_update_boost = models.FloatField(default=1.0)
    likes_count = models.PositiveIntegerField(default=0)
    comments_count = models.PositiveIntegerField(default=0)
    shares_count = models.PositiveIntegerField(default=0)
    ranking_score = models.FloatField(default=0.0, db_index=True)


class PostSave(models.Model):
    id = models.CharField(max_length=40, default=uuid.uuid4, primary_key=True)
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="saved_post")
    entity = models.ForeignKey(
        Entity,
        null=False,
        on_delete=models.DO_NOTHING,
    )
    saved_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        unique_together = ("post", "entity")


class NewsfeedIndex(DjangoCassandraModel):
    """
    One row = "post P belongs in entity B's feed", written on fan-out.

    `type` and `triggered_by` together are the REASON the row exists, which the
    newsfeed turns into the caption above a post ("@handle commented on this
    post"). Everything else here is addressing.

    WRITTEN BY THE WORKER, not by this service - see
    worker_service/internal/services/rabbitmq/handlers.go (BulkFanoutToCache,
    BackfillNewFriendFeed). This model is the read side and the schema of
    record; the helpers in newsfeed/helpers/query_functions.py that still write
    it are dead code left from before the worker took the job over.
    """

    # The viewer_id (the person who owns this feed)
    bucket = columns.Text(partition_key=True)
    post_id = columns.Text(primary_key=True)
    created_at = columns.DateTime(primary_key=True, clustering_order="DESC")
    author_id = columns.Text()

    # WHY this post is in that feed:
    #   fanout   - you follow the author. The default, and the case the feed
    #              deliberately shows NO caption for: "you follow them" is not
    #              a reason worth explaining.
    #   comment  - somebody you follow commented on it, which is what pulled in
    #              a post by an author you may not follow at all.
    #   suggested / sponsored - reserved, nothing writes them yet.
    type = columns.Text(required=True, default="fanout")

    # WHO caused it, which is not always the author: on a comment bump this is
    # the COMMENTER while author_id stays the post's writer. That gap is the
    # whole point - it is what lets the feed name the right person.
    #
    # Nullable on purpose. Rows written before this column existed have no
    # value, and the feed simply captions nothing for them rather than
    # guessing; they age out on the 14-day TTL below.
    triggered_by = columns.Text()

    # WHAT the post is - a PostKind value (feed | moment | thought). Not to be
    # confused with `type` above, which is why the row is here. Written by the
    # worker from newsfeed_post.on_feed; rows from before the column existed
    # read back None and count as feed (see post_kinds.index_row_kind).
    #
    # The column must exist in Astra BEFORE this model ships - cqlengine names
    # every column in its SELECTs. See newsfeed/cql/0001_*.cql.
    kind = columns.Text()

    __options__ = {
        # 14 days = 14 * 24 * 60 * 60
        "default_time_to_live": 1209600,
        # Optimization: Since you delete frequently, keep the grace period low
        "gc_grace_seconds": 86400,  # 1 day (standard for high-turnover caches)
    }

    class Meta:
        get_pk_field = "post_id"

    def __str__(self):
        return f"{self.bucket} - {self.post_id} at {self.created_at}"


class TrendingPool(DjangoCassandraModel):
    # The partition key: "global", "gaming", "fitness", etc.
    # experiment between 100 or 1000 for trending post scores
    category = columns.Text(partition_key=True)

    # Unique post identifier for Postgres hydration
    post_id = columns.Text(primary_key=True)
    created_at = columns.DateTime(primary_key=True, clustering_order="DESC")
    author_id = columns.Text()

    # PostKind value, same meaning as NewsfeedIndex.kind. Nothing writes this
    # table yet; whatever does must set it (None counts as feed).
    kind = columns.Text()

    __options__ = {
        "default_time_to_live": 259200,  # 3 days
        "gc_grace_seconds": 86400,
    }

    class Meta:
        get_pk_field = "post_id"
