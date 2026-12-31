from datetime import date

from django.db.models import Count
from rest_framework import serializers
from .models import (
    Post,
    PostTag,
    PostPrivacy,
    PostReference,
    Emoji,
    PreviewCount,
    Comment,
    CommentPreviewCount,
    ActivityCount,
    CountType,
    PostScore,
    PostSave,
)
from user.serializers import AccountPreviewSerializer
from entity.serializers import EntitySerializer
from community.models import Realm
from .services.link_preview import extract_first_url, get_preview
from community.posts import (
    community_for_post,
    community_metadata,
    viewer_reaction_identity,
)
from community.post_policy import project_contribution


class CommunityContributionMixin:
    def to_representation(self, instance):
        data = super().to_representation(instance)
        viewer = getattr(self.context.get("request"), "entity", None)
        post = instance if isinstance(instance, Post) else instance.post
        community = community_for_post(post)
        if community is None and not instance.is_anonymous:
            data.pop("is_anonymous", None)
            return data
        data = project_contribution(
            data,
            is_anonymous=instance.is_anonymous,
            owner_id=instance.entity_id,
            viewer_id=getattr(viewer, "pk", None),
        )
        if community is not None:
            request = self.context.get("request")
            reaction_viewer = (
                viewer
                if getattr(getattr(request, "user", None), "is_authenticated", False)
                else None
            )
            data["entity_reaction_is_anonymous"] = viewer_reaction_identity(
                instance, reaction_viewer
            )
        # NewsfeedView revalidates named social reasons against current
        # comments and connections. Destination metadata is independent.
        if isinstance(instance, Post) and community is not None:
            # Anonymous post authors stay masked. A separately named commenter
            # may still explain the card, only after current activity checks.
            reason = self.context.get("validated_community_comment_reasons", {}).get(str(instance.pk))
            if (
                instance.is_anonymous
                and reason
                and reason.get("type") == "comment"
                and str(reason.get("entity", {}).get("id")) != str(instance.entity_id)
            ):
                data["feed_reason"] = reason
            data["community"] = community_metadata(
                community,
                viewer,
                membership_cache=self.context.setdefault("community_memberships", {}),
            )
        return data


class PostTagSerializer(serializers.ModelSerializer):
    entity = EntitySerializer(read_only=True)

    class Meta:
        model = PostTag
        fields = "__all__"


class PostPrivacySerializer(serializers.ModelSerializer):
    class Meta:
        model = PostPrivacy
        fields = "__all__"


class OrderedPostReferences(serializers.ListSerializer):
    def to_representation(self, data):
        # Stable append order for every read path, including prefetch results.
        items = data.all() if hasattr(data, "all") else data
        ordered = sorted(items, key=lambda item: (item.date_posted, item.reference_id))
        return super().to_representation(ordered)


class PostReferenceSerializer(serializers.ModelSerializer):
    is_edited = serializers.BooleanField(read_only=True)

    class Meta:
        model = PostReference
        fields = "__all__"

        read_only_fields = ["is_edited"]
        list_serializer_class = OrderedPostReferences


class PreviewCountSerializer(serializers.ModelSerializer):
    class Meta:
        model = PreviewCount
        fields = ["count", "emoji"]


class CountTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = CountType
        fields = "__all__"


class ActivityCountSerializer(serializers.ModelSerializer):
    class Meta:
        model = ActivityCount
        fields = ["count_type", "count"]


class PostScoreSerializer(serializers.ModelSerializer):
    class Meta:
        model = PostScore
        fields = "__all__"


class RealmPreviewSerializer(serializers.ModelSerializer):
    class Meta:
        model = Realm
        fields = [
            "id",
            "realm_id",
            "name",
            "profile",
            "type",
            "is_verified",
            "slug",
        ]


class PostCardListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        posts = list(data.all() if hasattr(data, "all") else data)
        scene_counts = {post.pk: 0 for post in posts if post.content_type == "scene"}
        if scene_counts:
            scene_counts.update(
                PostSave.objects.filter(post_id__in=scene_counts)
                .values_list("post_id")
                .annotate(total=Count("pk"))
            )
            self.child.scene_save_counts = scene_counts
        return super().to_representation(posts)


class PostSerializer(CommunityContributionMixin, serializers.ModelSerializer):
    tagging = PostTagSerializer(many=True, read_only=True)
    privacy_entity = PostPrivacySerializer(many=True, read_only=True)
    references = PostReferenceSerializer(many=True, read_only=True)
    map_info = serializers.SerializerMethodField()
    preview = PreviewCountSerializer(read_only=True, many=True)
    entity_reaction = serializers.CharField()
    entity = EntitySerializer(read_only=True)
    score = PostScoreSerializer(read_only=True)
    is_saved = serializers.BooleanField(read_only=True)
    link_preview = serializers.SerializerMethodField()
    feed_reason = serializers.SerializerMethodField()
    is_edited = serializers.BooleanField(read_only=True)

    def get_map_info(self, post):
        from maps.places import post_map_info

        return post_map_info(post)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.content_type == "event" or instance.file_type == "shared_event":
            from django.http import Http404
            from event.feature import enabled
            from event.models import Series
            from event.presentation import event_data
            from event.views import slot_data

            request = self.context.get("request")
            actor = getattr(request, "entity", None) or self.context.get("event_viewer")
            reference = (instance.details or {}).get("shared_event") if instance.file_type == "shared_event" else None
            series = None
            shared_id = reference.get("event_id") if isinstance(reference, dict) else None
            if shared_id and actor and not hasattr(self, "_calendar_enabled"):
                self._calendar_enabled = enabled()
            if actor and (instance.file_type != "shared_event" or shared_id and self._calendar_enabled):
                lookup = {"pk": shared_id} if shared_id else {"announcement_reference": instance.pk}
                series = Series.objects.filter(**lookup).exclude(access=Series.Access.ONLY_ME).select_related(
                    "realm__parent", "place", "map_item"
                ).first()
            data["event"] = None
            if series is not None:
                try:
                    raw_slot = reference.get("occurrence_id") if shared_id else None
                    slot = date.fromisoformat(raw_slot) if raw_slot else None
                    data["event"] = event_data(series, actor, slot_data(series, slot), include_meeting=False)
                except (Http404, TypeError, ValueError):
                    pass
        if instance.content_type == "scene":
            counts = getattr(self, "scene_save_counts", {})
            data["saves_count"] = (
                counts[instance.pk]
                if instance.pk in counts
                else instance.saved_post.count()
            )
        return data

    def get_link_preview(self, obj):
        if self.context.get("suppress_link_previews"):
            return None
        url = extract_first_url(obj.caption or "")
        if not url:
            return None
        previews = self.context.setdefault("post_link_previews", {})
        if url not in previews:
            previews[url] = get_preview(url)
        return previews[url]

    def get_feed_reason(self, obj):
        """
        Why this post is in the viewer's feed, for the caption above the card
        ("@handle commented on this post").

        Comes from CONTEXT, not from the post: the reason is a property of the
        row that put the post in one person's feed, not of the post itself -
        the same post is in one feed because you follow its author and in
        another because a third party commented on it. Only NewsfeedView knows
        that, and only it passes `feed_reasons`.

        Null everywhere else, and null for the reasons the feed does not
        explain (see SILENT_FEED_REASONS) - the field is always present so a
        client can read it without checking which endpoint it came from.
        """
        reasons = self.context.get("feed_reasons")
        if not reasons:
            return None

        return reasons.get(str(obj.post_id))

    class Meta:
        model = Post
        exclude = ("map_place", "map_latitude", "map_longitude")

        read_only_fields = ["is_edited", "approval"]
        list_serializer_class = PostCardListSerializer


class EmojiSerializer(serializers.ModelSerializer):
    class Meta:
        model = Emoji
        fields = "__all__"


class CommentPreviewCountSerializer(serializers.ModelSerializer):
    class Meta:
        model = CommentPreviewCount
        # Same shape as PreviewCountSerializer so the client can render a
        # comment's reaction row with the post's component unchanged.
        fields = ["count", "emoji"]


class CommentSerializer(CommunityContributionMixin, serializers.ModelSerializer):
    entity = EntitySerializer(read_only=True)
    link_preview = serializers.SerializerMethodField()
    reply_count = serializers.SerializerMethodField()
    preview = CommentPreviewCountSerializer(read_only=True, many=True)
    entity_reaction = serializers.SerializerMethodField()
    is_edited = serializers.BooleanField(read_only=True)

    def get_entity_reaction(self, obj):
        # Annotated by CommentsView for the viewer; absent for a guest (the
        # comments GET is AllowAny) and for any other consumer, where "no
        # reaction" is the right answer anyway.
        return getattr(obj, "entity_reaction", None)

    def get_link_preview(self, obj):
        url = extract_first_url(obj.text or "")
        return get_preview(url) if url else None

    def get_reply_count(self, obj):
        # Annotated by the view for the top-level list ("View 3 replies").
        # Read defensively: the replies list doesn't annotate it (a reply
        # never has children - threads are two levels deep, see
        # Comment.parent_comment), and neither does any other consumer, but
        # the key should still be present and 0 rather than missing.
        return getattr(obj, "reply_count", 0)

    class Meta:
        model = Comment
        fields = "__all__"

        read_only_fields = ["is_edited"]


class PostBasicSerializer(CommunityContributionMixin, serializers.ModelSerializer):
    entity = EntitySerializer(read_only=True)
    is_edited = serializers.BooleanField(read_only=True)

    class Meta:
        model = Post
        fields = "__all__"

        read_only_fields = ["is_edited"]


class PostSaveSerializer(serializers.ModelSerializer):
    post = PostBasicSerializer(read_only=True)

    class Meta:
        model = PostSave
        fields = "__all__"
