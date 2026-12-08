from newsfeed.services.post_cards import unavailable_post_card
from django.conf import settings
from django.shortcuts import render
from django.http import HttpResponse
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated, AllowAny
from django.db import models
from django.db.models import (
    Q,
    CharField,
    Count,
    Exists,
    OuterRef,
    Subquery,
    Value,
    Case,
    When,
    IntegerField,
    FloatField,
    BooleanField,
    F,
)
from django.db.models.functions import Coalesce
from django.db import transaction, connection
from .models import (
    PostKind,
    allows_replies,
    Post,
    Emoji,
    Reaction,
    PreviewCount,
    Comment,
    CommentReaction,
    CommentPreviewCount,
    ActivityCount,
    PostScore,
    PostSave,
    PostTag,
    NewsfeedIndex,
)
from user.models import Account
from .serializers import (
    PostSerializer,
    PostTagSerializer,
    EmojiSerializer,
    PreviewCountSerializer,
    CommentSerializer,
    CommentPreviewCountSerializer,
    ActivityCountSerializer,
    PostScoreSerializer,
    PostSaveSerializer,
)
from user.serializers import ConnectionSerializer
from entity.serializers import EntitySerializer
from rest_framework.pagination import PageNumberPagination
from user.services.connections import ConnectionHelpers
from user.services.mongohelpers import NotificationService
from .drf_permissions import AllowsInternalService
from .services.link_preview import extract_first_url, get_preview, fetch_image
from .services.post_cards import load_post_cards, prefetch_post_cards
from .services.home_pagination import FRIENDS, HomeFeedCursor, TRENDING_LIMIT
from .services.comment_mentions import (
    comment_push_route,
    extract_mention_handles,
    notify_comment_mentions,
    resolve_mentioned_entities,
)
from entity.utils import (
    get_entity_display_username,
    get_entity_profile_path,
    get_entity_profile_picture,
)
from interests.services.affinity import bump_interest_affinity
from user_service.services import push
from user_service.services.rabbitmq import RabbitMQClient, Queues
from .services.media_release import (
    UploadRejected,
    attach_upload,
    comment_items,
    post_items,
    publish_media_release,
    resolve_comment_upload,
)
from user_service.services.redis import RedisPubSubClient
from django.utils.timezone import now
from datetime import datetime
from .helpers.query_functions import (
    save_viewcache_engagements,
    update_ranking_score,
    interaction_score_bump,
    follower_interaction_score_bump,
    SILENT_FEED_REASONS,
    fetch_friends_posts,
    fetch_trending_posts,
    resolved_interest_categories,
)
import uuid
from community.models import Follow, Realm
from entity.models import Entity
from django.shortcuts import get_object_or_404
from django.http import Http404
from user.utils.blocking import get_blocked_account_ids, is_blocked
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from entity.ownership import assert_owns
from entity.permissions import Permission
from entity.drf_permissions import RequiresPermission
from entity.services.follows import get_profile_relationship_state
from interests.services.hashtags import save_comment_hashtags
from newsfeed.services.content_tagging import queue_comment
from newsfeed.services.post_visibility import visible_posts_filter, can_view_post
from community.post_access import CommunityPostAccessMixin
from community.posts import (
    community_home_filter,
    community_for_post,
    assert_anonymous_upload,
    assert_removable_tag,
    request_anonymity,
    viewer_reaction_identity_annotations,
    profile_anonymity_filter,
    can_read_community,
)
from community.notifications import notify_community_activity
from newsfeed.services.post_kinds import (
    FEED_KINDS,
    TRENDING_KINDS,
    PROFILE_KINDS,
    PREVIEW_KINDS,
    SAVED_KINDS,
    is_live,
    live_kinds_filter,
)
from newsfeed.services.post_realtime import (
    publish_comment_created,
    publish_comment_reaction,
    publish_post_reaction,
)
import logging

logger = logging.getLogger(__name__)


class Pagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = "page_size"


class NewsfeedView(CommunityPostAccessMixin, APIView):
    allow_author_withdrawal = True
    permission_classes = [IsAuthenticated]
    pagination_class = Pagination

    @staticmethod
    def _resolve_feed_reasons(feed_rows, viewer_entity, *, posts=None, connection_ids=None):
        """
        Turn the raw Cassandra rows into the `feed_reason` each post carries.

        `feed_rows` is {post_id: (type, triggered_by)} straight off the index;
        the result is {post_id: {"type": ..., "entity": <EntitySerializer>}},
        with only the posts that actually have something to say.

        DROPPED HERE rather than filtered in the client:

        * `fanout` and the reserved kinds (SILENT_FEED_REASONS) - "you follow
          them" is not a reason worth explaining, and a value this build does
          not recognise is not one it can phrase.
        * rows with no `triggered_by` - written before that column existed, and
          a reason with nobody in it is not a reason. They age out on the
          index's own TTL.
        * anything the viewer triggered themselves - "you commented on this
          post" tells them something they already know.

        The entities are resolved in ONE query with their concrete side joined,
        not per post: a page of ten comment-bumped posts would otherwise be ten
        round trips plus a lookup each for the account/realm/bot behind them.
        """
        if not feed_rows:
            return {}

        wanted = {
            post_id: (row_type, str(triggered_by))
            for post_id, (row_type, triggered_by) in feed_rows.items()
            if row_type not in SILENT_FEED_REASONS
            and triggered_by
            and str(triggered_by) != str(viewer_entity.id)
        }

        if not wanted:
            return {}

        # Cassandra reasons outlive comment edits/deletes and membership
        # changes. Validate the caption against current stored activity before
        # resolving an actor's identity. Reuse the already authorized Home page.
        if posts is None:
            posts = Post.objects.filter(
                visible_posts_filter(viewer_entity), post_id__in=wanted,
                deleted_at=None,
            ).prefetch_related("tagging__entity__realms")
        post_map = {str(post.pk): post for post in posts}
        if connection_ids is None:
            connection_ids = ConnectionHelpers(viewer_entity).get_connections()
        connections = {str(entity_id) for entity_id in connection_ids}
        named_comments = {
            (str(post_id), str(actor_id))
            for post_id, actor_id in Comment.objects.filter(
                post_id__in=[pid for pid, (kind, _) in wanted.items() if kind == "comment"],
                entity_id__in=[actor for kind, actor in wanted.values() if kind == "comment"],
                is_anonymous=False, deleted_at=None,
            ).values_list("post_id", "entity_id")
        }
        safe = {}
        for post_id, reason in wanted.items():
            post = post_map.get(str(post_id))
            if post is None:
                continue
            row_type, actor_id = reason
            if row_type == "comment" and (str(post_id), actor_id) not in named_comments:
                continue
            community = community_for_post(post)
            if community is not None and (
                row_type != "comment"
                or actor_id not in connections
                or not can_read_community(community, viewer_entity)
            ):
                continue
            safe[post_id] = reason
        wanted = safe
        if not wanted:
            return {}

        entities = {
            str(item.id): item
            for item in Entity.objects.filter(
                id__in={trigger for _, trigger in wanted.values()}
            ).select_related("users", "realms", "bots")
        }

        reasons = {}
        for post_id, (row_type, trigger_id) in wanted.items():
            actor = entities.get(trigger_id)
            # A trigger that no longer resolves (deleted account, deleted page)
            # leaves nobody to name, so the post simply shows no caption rather
            # than an empty one.
            if actor is None:
                continue

            reasons[str(post_id)] = {
                "type": row_type,
                "entity": EntitySerializer(actor).data,
            }

        return reasons

    @staticmethod
    def _home_cards(entity, connections_list, followed_realm_ids, blocked_account_ids,
                    candidate_post_ids, source, *, prefetch=True):
        return (
            load_post_cards(Post.objects.all(), prefetch=prefetch)
            .annotate(
                is_friend=Case(
                    When(
                        Q(entity_id__in=connections_list)
                        | Q(entity_id__in=followed_realm_ids),
                        then=Value(0.8),
                    ),
                    default=Value(0.0),
                    output_field=FloatField(),
                ),
                is_friend_tagged=Case(
                    When(tagging__entity_id__in=connections_list, then=Value(0.5)),
                    default=Value(0.0),
                    output_field=FloatField(),
                ),
                is_saved=Exists(
                    PostSave.objects.filter(post=OuterRef("pk"), entity=entity)
                ),
                **viewer_reaction_identity_annotations(entity),
                entity_reaction=Coalesce(
                    Subquery(
                        Reaction.objects.filter(
                            post=OuterRef("pk"), entity=entity
                        ).values("emoji_id")[:1]
                    ),
                    Value(None),
                ),
            )
            .filter(
                visible_posts_filter(entity),
                community_home_filter(entity.id, connections_list),
                # Moments and thoughts fan out into the same buckets; the
                # kind list is what decides whether this feed serves them.
                live_kinds_filter(
                    FEED_KINDS if source == FRIENDS else TRENDING_KINDS
                ),
                post_id__in=candidate_post_ids,
                deleted_at=None,
                is_archived=False,
            )
            .exclude(entity_id__in=blocked_account_ids)
            # The bucket is fanned out on write, so a post can sit in it
            # from before its author narrowed their audience (going
            # private rewrites existing posts). The filter above is what
            # keeps those from being served; the bucket row is harmless
            # once it can never hydrate.
            .distinct()
            .order_by(
                "-is_friend",
                "-is_friend_tagged",
                "-score__ranking_score",
            )
        )

    def _serialize_home(self, request, posts, feed_rows, connection_ids):
        feed_reasons = self._resolve_feed_reasons(
            feed_rows, request.entity, posts=posts, connection_ids=connection_ids,
        )
        return PostSerializer(
            posts,
            many=True,
            context={
                "request": request,
                "feed_reasons": feed_reasons,
                "validated_community_comment_reasons": feed_reasons,
            },
        ).data

    @staticmethod
    def _home_rank(post):
        score = getattr(post, "score", None)
        ranking = score.ranking_score if score else None
        # Match PostgreSQL's DESC order, including NULLS FIRST.
        return (-post.is_friend, -post.is_friend_tagged, ranking is not None,
                -(ranking or 0), post.pk)

    def _cursor_page(self, request, page_size, connections, following, blocked):
        entity_id = request.entity.id
        token = request.query_params.get("cursor")
        if token is not None:
            cursor = HomeFeedCursor.load(entity_id, token)
        else:
            try:
                size = int(page_size)
            except (TypeError, ValueError):
                raise ValidationError({"page_size": "Enter a number from 1 to 50."})
            if not 1 <= size <= 50:
                raise ValidationError({"page_size": "Enter a number from 1 to 50."})
            cursor = HomeFeedCursor(size)

        def load_trending():
            return fetch_trending_posts(
                entity_id, TRENDING_LIMIT, TRENDING_LIMIT,
                resolved_interest_categories(request.entity),
            )

        def load_cards(ids, source):
            return self._home_cards(
                request.entity, connections, following, blocked, ids, source,
                prefetch=False,
            )

        posts, feed_rows, has_more = cursor.read_page(
            lambda size, after: fetch_friends_posts(entity_id, size, after=after),
            load_trending,
            load_cards,
        )
        posts.sort(key=self._home_rank)
        prefetch_post_cards(posts)
        results = self._serialize_home(request, posts, feed_rows, connections)
        return Response({
            "count": len(results),
            "next": cursor.save(entity_id) if has_more else None,
            "previous": None,
            "results": results,
        })

    @staticmethod
    def _queue_home_views(entity, viewcache):
        if viewcache:
            # The worker also updates interest affinity from these views.
            RabbitMQClient.publish_on_commit(
                Queues.SAVE_VIEWCACHE_ENGAGEMENTS,
                {"entity_id": entity.id, "view_cache": viewcache},
            )

    def post(self, request):
        entity = self.request.entity
        try:
            page_size = request.query_params.get("page_size", 10)

            connections = ConnectionHelpers(entity)
            connections_list = connections.get_connections()
            # Was values_list("follower_id"), which returned the CURRENT
            # entity's own id for every row rather than the things it follows -
            # so this list was effectively useless. followee_id is the target.
            followed_realm_ids = list(
                Follow.objects.filter(follower=entity, status=True).values_list(
                    "followee_id", flat=True
                )
            )
            blocked_account_ids = get_blocked_account_ids(entity)

            viewcache = request.data.get("viewcache", [])
            if request.query_params.get("pagination") == "cursor" or "cursor" in request.query_params:
                response = self._cursor_page(
                    request, page_size, connections_list, followed_realm_ids, blocked_account_ids,
                )
                # Clients retain the view cache after a rejected page request.
                self._queue_home_views(entity, viewcache)
                return response

            current_mode = RedisPubSubClient.get_and_toggle_feed_mode(entity.id)
            self._queue_home_views(entity, viewcache)
            # {post_id: (type, triggered_by)} for the fanned-out feed, empty
            # for trending. Trending posts have no per-viewer reason to give -
            # nobody put them there, they are simply popular - so they carry no
            # caption, which is also what "fanout" gets.
            feed_rows = {}

            if current_mode == "friends":
                feed_rows = fetch_friends_posts(entity.id, page_size)
                candidate_post_ids = list(feed_rows.keys())

                if not candidate_post_ids:
                    feed_rows = {}
                    candidate_post_ids = fetch_trending_posts(
                        entity.id, page_size, 100, resolved_interest_categories(entity)
                    )
                    current_mode = "trending"
                    RedisPubSubClient.update_feed_mode(entity.id, current_mode)
            else:
                candidate_post_ids = fetch_trending_posts(
                    entity.id, page_size, 100, resolved_interest_categories(entity)
                )

                if not candidate_post_ids:
                    feed_rows = fetch_friends_posts(entity.id, page_size)
                    candidate_post_ids = list(feed_rows.keys())
                    current_mode = "friends"
                    RedisPubSubClient.update_feed_mode(entity.id, current_mode)

            hydrated_posts = self._home_cards(
                entity, connections_list, followed_realm_ids, blocked_account_ids,
                candidate_post_ids, current_mode,
            )
            results = self._serialize_home(request, hydrated_posts, feed_rows, connections_list)
            is_page_matched = len(results) == len(candidate_post_ids)
            will_still_paginate = len(results) == int(page_size)
            is_next = will_still_paginate if is_page_matched else None

            return Response(
                {
                    "count": len(candidate_post_ids),
                    "next": is_next,
                    "previous": None,
                    "results": results,
                }
            )
        except APIException:
            raise
        except Exception as e:
            logger.exception("NewsfeedView.post failed")
            return Response(str(e), status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def put(self, request):
        from .services.post_editing import post_patch, update_post
        from rest_framework.exceptions import ValidationError

        try:
            if not isinstance(request.data, dict):
                raise ValidationError(
                    {"body": "Send an object with post_id and fields"}
                )
            post, changed = update_post(
                request=request,
                post_id=request.data.get("post_id"),
                fields=request.data.get("fields", {}),
            )
            return Response(
                {
                    "status": True,
                    "message": "Post updated" if changed else "Post unchanged",
                    "reference": post.post_id,
                    "changed": changed,
                    "post": post_patch(post),
                },
                status=status.HTTP_200_OK,
            )
        except (APIException, Http404):
            raise
        except Exception as e:
            logger.exception("NewsfeedView.put failed")
            return Response(str(e), status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def delete(self, request):
        user = self.request.user
        try:
            post_ids = request.data.get("post_ids")

            if len(post_ids) > 0:
                entity = getattr(request, "entity", None)
                owned_count = Post.objects.filter(
                    post_id__in=post_ids, entity_id=getattr(entity, "id", None)
                ).count()
                if entity is None or owned_count != len(post_ids):
                    raise PermissionDenied("You do not own all of the specified posts.")

                # The ACTING entity, not the account behind it. Deleting while
                # acting as a page used to record the person, not the page.
                Post.objects.filter(post_id__in=post_ids).update(
                    deleted_at=now(), deleted_by=entity
                )
                from community.admin_notifications import settle_withdrawn_review_notices
                settle_withdrawn_review_notices(post_ids)
                # Their files go too, unless still used or reported.
                publish_media_release(post_items(post_ids))

            return Response(
                {
                    "status": True,
                    "message": "Post/s has been deleted",
                    "reference": post_ids,
                },
                status=status.HTTP_200_OK,
            )
        except PermissionDenied:
            raise
        except Exception as e:
            logger.exception("NewsfeedView.delete failed")
            return Response(str(e), status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class NewsfeedProfileView(CommunityPostAccessMixin, APIView):
    def get_permissions(self):
        if self.request.method in ["POST"]:
            return [AllowAny()]
        return super().get_permissions()

    def get_authenticators(self):
        """
        VIEW LEVEL FIX: If a guest visits without an 'x-access-token' header,
        completely strip the authentication class out of this execution thread.
        This stops the custom backend from throwing "Token not defined" errors!
        """
        if self.request.method in ["POST"]:
            token = self.request.headers.get("x-access-token")
            if not token:
                return ()  # Returns an empty tuple, bypassing your custom backend entirely for guests!

        return super().get_authenticators()

    pagination_class = Pagination

    def post(self, request, username):
        user = self.request.user
        entity = getattr(self.request, "entity", None)
        try:
            archive_param = request.query_params.get("archive", False)
            archive = True if archive_param == "true" else False

            user_reaction_subquery = Reaction.objects.filter(
                post=OuterRef("pk"), entity=entity
            ).values("emoji_id")[:1]

            viewcache = request.data.get("viewcache", [])

            # Public share pages can send cached views without an acting entity.
            if (
                entity is not None
                and getattr(user, "is_authenticated", False)
                and user.username != username
                and viewcache
            ):
                RabbitMQClient.publish_on_commit(
                    Queues.SAVE_VIEWCACHE_ENGAGEMENTS,
                    {"entity_id": entity.id, "view_cache": viewcache},
                )

            realm_match = Realm.objects.filter(slug=username).first()
            target_account = Account.objects.filter(username=username).first()
            if realm_match is None and target_account is None:
                realm_match = Realm.objects.filter(
                    realm_id=username, type="community"
                ).first()

            # Profile privacy is a USER setting, so only a user profile is
            # gated here. A realm falls through: Realm.is_private means
            # "invite-only group" and is enforced by the join/invite rules,
            # and membership is a Member row rather than a Follow - running
            # realms through this gate hid every private group's feed from
            # its own members.
            target_entity = target_account.entity if target_account else None

            state = get_profile_relationship_state(entity, target_entity)
            can_view = state["can_view"]

            if not can_view:
                empty_paginator = self.pagination_class()
                empty_page = empty_paginator.paginate_queryset(
                    Post.objects.none(), request, view=self
                )
                return empty_paginator.get_paginated_response(
                    PostSerializer(empty_page, many=True).data
                )

            if not realm_match and isinstance(entity, Entity):
                if target_account and is_blocked(entity, target_account.entity):
                    empty_paginator = self.pagination_class()
                    empty_page = empty_paginator.paginate_queryset(
                        Post.objects.none(), request, view=self
                    )
                    return empty_paginator.get_paginated_response(
                        PostSerializer(empty_page, many=True).data
                    )

            profile_filter = Q(
                Q(
                    Q(entity__users__username=username)
                    | Q(tagging__entity__users__username=username)
                )
                | Q(
                    Q(entity__realms__slug=username)
                    | Q(tagging__entity__realms__slug=username)
                )
            )

            if realm_match and realm_match.type == "community":
                profile_filter = Q(tagging__entity_id=realm_match.entity_id)
            else:
                profile_owner_id = (
                    target_account.entity_id
                    if target_account
                    else realm_match.entity_id
                    if realm_match
                    else None
                )
                profile_filter &= profile_anonymity_filter(
                    getattr(entity, "pk", None), profile_owner_id
                )

            if archive:
                profile_filter = Q(entity=entity)

            queryset = (
                load_post_cards(Post.objects.all())
                .filter(profile_filter)
                .annotate(
                    is_saved=Exists(
                        PostSave.objects.filter(post=OuterRef("pk"), entity=entity)
                    ),
                    **viewer_reaction_identity_annotations(entity),
                    entity_reaction=Coalesce(
                        Subquery(user_reaction_subquery), Value(None)
                    ),
                )
                # can_view above answers "may I see this PROFILE"; this
                # answers "may I see each POST". They are separate: a public
                # profile can still hold connections-only posts, which is
                # exactly what an author who went private and back leaves
                # behind.
                .filter(
                    visible_posts_filter(entity),
                    # Also the archive's "Feed" tab (archive=true): moments
                    # have their own archive endpoint, MomentArchiveView.
                    live_kinds_filter(PROFILE_KINDS),
                    deleted_at=None,
                    is_archived=archive,
                )
                .distinct()
                .order_by("-date_posted")
            )

            paginator = self.pagination_class()
            paginated_queryset = paginator.paginate_queryset(
                queryset, request, view=self
            )

            serialized_result = PostSerializer(
                paginated_queryset, many=True, context={"request": request}
            )
            data = paginator.get_paginated_response(serialized_result.data)

            return data
        except Exception as e:
            logger.exception("NewsfeedProfileView.post failed")
            return Response(str(e), status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class NewsfeedPostPreviewView(CommunityPostAccessMixin, APIView):
    def get_permissions(self):
        if self.request.method in ["GET"]:
            return [AllowAny()]
        return super().get_permissions()

    def get_authenticators(self):
        """
        VIEW LEVEL FIX: If a guest visits without an 'x-access-token' header,
        completely strip the authentication class out of this execution thread.
        This stops the custom backend from throwing "Token not defined" errors!
        """
        if self.request.method in ["GET"]:
            token = self.request.headers.get("x-access-token")
            if not token:
                return ()  # Returns an empty tuple, bypassing your custom backend entirely for guests!

        return super().get_authenticators()

    def get(self, request, post_id):
        user = self.request.user
        entity = getattr(self.request, "entity", None)
        try:
            user_reaction_subquery = Reaction.objects.filter(
                post=OuterRef("pk"), entity=entity
            ).values("emoji_id")[:1]

            queryset = (
                load_post_cards(Post.objects.all())
                .annotate(
                    is_saved=Exists(
                        PostSave.objects.filter(post=OuterRef("pk"), entity=entity)
                    ),
                    **viewer_reaction_identity_annotations(entity),
                    entity_reaction=Coalesce(
                        Subquery(user_reaction_subquery), Value(None)
                    ),
                )
                .get(post_id=post_id)
            )

            # Reachable by post id alone, with no auth for guests, so this is
            # the one path where a restricted post would otherwise be a
            # public link. 404 rather than 403: whether a given post id
            # exists is itself part of what is being withheld.
            if not can_view_post(queryset, entity):
                return Response(
                    {"message": "Post not available"},
                    status=status.HTTP_404_NOT_FOUND,
                )

            # Kinds this page serves, live. The author is the exception: their
            # own posts open whatever the kind and however old, which is how the
            # moment archive shows an expired moment. Same 404 as above, for the
            # same reason.
            is_author = entity is not None and str(queryset.entity_id) == str(entity.id)
            if not is_author and not (
                queryset.on_feed in PREVIEW_KINDS and is_live(queryset)
            ):
                return Response(
                    {"message": "Post not available"},
                    status=status.HTTP_404_NOT_FOUND,
                )

            serialized_result = PostSerializer(queryset, context={"request": request})
            result = serialized_result.data

            if result["deleted_at"] or result["is_archived"]:
                return Response(
                    unavailable_post_card(result),
                    status=status.HTTP_200_OK,
                )
            else:
                return Response(result, status=status.HTTP_200_OK)
        except Exception as e:
            logger.exception("NewsfeedPostPreviewView.get failed")
            return Response(str(e), status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class EmojisView(APIView):
    def get_permissions(self):
        if self.request.method in ["GET"]:
            return [AllowAny()]
        return super().get_permissions()

    def get_authenticators(self):
        """
        VIEW LEVEL FIX: If a guest visits without an 'x-access-token' header,
        completely strip the authentication class out of this execution thread.
        This stops the custom backend from throwing "Token not defined" errors!
        """
        if self.request.method in ["GET"]:
            token = self.request.headers.get("x-access-token")
            if not token:
                return ()  # Returns an empty tuple, bypassing your custom backend entirely for guests!

        return super().get_authenticators()

    def get(self, request):
        user = self.request.user
        try:
            queryset = Emoji.objects.all()

            serialized_result = EmojiSerializer(queryset, many=True)

            return Response(serialized_result.data, status=status.HTTP_200_OK)
        except Exception as e:
            logger.exception("EmojisView.get failed")
            return Response(str(e), status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _reaction_kind(post):
    """Notification type and destination for the reacted-to content."""
    if post.on_feed in (PostKind.MOMENT, PostKind.THOUGHT):
        return post.on_feed
    return "post"


def _reaction_push_route(post):
    """
    Where tapping a reaction push opens in the app, or "" for the
    notifications list.

    The push goes to the post's OWNER, so a moment opens "my moments, starting
    at this one" - `self` is whichever entity the device is acting as, which is
    always the owner, since pushes are addressed per entity session. The viewer
    falls back to the archive once the moment has expired. A thought has no
    screen of its own in the app, so it lands where the in-app row does.
    """
    if post.on_feed == PostKind.MOMENT:
        return f"/moments/self?post={post.post_id}"
    if post.on_feed == PostKind.THOUGHT:
        return ""
    return f"/post/{post.post_id}"


def _post_push_image(post):
    """
    A still of the post a push is about (reacted to, commented on), for the
    push's expanded view, or None.

    Only ever a STILL: the app downloads it before it can post the
    notification, so a video URL would pull the whole clip over the wire just
    to fail decoding it. A moment encoded on the device (always a video) has a
    poster for exactly this. Thoughts are text, and a shared post's media is
    someone else's post, so neither gets one.
    """
    if post.file_type == "shared_post":
        return None
    poster = (post.details or {}).get("poster")
    if isinstance(poster, dict) and poster.get("url"):
        return poster["url"]
    for ref in post.references.all():
        if (ref.reference_media_type or "").startswith("image"):
            return ref.reference
    return None


def _ephemeral_reaction_refusal(post, entity):
    """
    The response refusing a reaction to a moment or thought that cannot take
    one - expired, not visible to the reactor, or with its author's "allow
    replies & reactions" off - or None to go ahead. Of a feed post only one
    thing is asked: that it has not been deleted.

    Removing a reaction (DELETE) is deliberately NOT gated: taking yours back
    must work even after the moment expires or replies are turned off.
    """
    if post.on_feed == PostKind.FEED:
        # The preview endpoint still serves a deleted post (caption emptied),
        # so a client could open one and react - reaching its author as a
        # notification about a post that no longer exists.
        if post.deleted_at is not None:
            return Response(
                {"message": "This post is not available"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return None
    # Archived by its author: off everyone's screen, so nothing to react to.
    if (
        post.deleted_at is not None
        or post.is_archived
        or not is_live(post)
        or not can_view_post(post, entity)
    ):
        return Response(
            {"message": f"This {post.on_feed} is not available"},
            status=status.HTTP_404_NOT_FOUND,
        )
    if not allows_replies(post):
        return Response(
            {"message": f"Reactions are turned off for this {post.on_feed}"},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


class PostReactionsView(CommunityPostAccessMixin, APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        try:
            user = self.request.user
            entity = self.request.entity
            post_id = request.data.get("post_id")
            emoji_id = request.data.get("emoji_id")

            post = Post.objects.get(post_id=post_id)
            emoji = Emoji.objects.get(emoji_id=emoji_id)

            refusal = _ephemeral_reaction_refusal(post, entity)
            if refusal is not None:
                return refusal

            new_reaction_id = str(uuid.uuid4())

            with transaction.atomic():
                reaction = Reaction.objects.create(
                    reaction_id=new_reaction_id,
                    post=post,
                    entity=entity,
                    emoji=emoji,
                    is_anonymous=request_anonymity(request, post),
                )

                # Created on first use rather than pre-seeded for every
                # (post, emoji) pair - a zero row is indistinguishable from no
                # row to every reader (the clients filter count > 0, and the
                # emoji picker reads the Emoji table, not this one). The
                # unique constraint on (post, emoji) is what makes this safe
                # under concurrent reactions: get_or_create catches the
                # IntegrityError and re-reads instead of double-counting.
                preview_count_obj, _ = PreviewCount.objects.get_or_create(
                    post=post, emoji=emoji, defaults={"count": 0}
                )
                preview_count_obj.count += 1
                preview_count_obj.save()

                # Wakes anyone reading this post so their reaction row moves.
                # Distinct from the author notification further down: that one
                # is addressed to the post's owner wherever they are, this
                # reaches whoever happens to have the post open.
                publish_post_reaction(
                    post_id, entity, "added", is_anonymous=reaction.is_anonymous
                )

                # likes_count is NOT incremented here any more. The worker's
                # UpdateRankingScore adjusts the counter itself as part of
                # recomputing the score, so doing it here too counts twice.
                #
                # Published on commit, never inline: the worker reads these rows
                # back on another connection and would otherwise score the
                # pre-change state.
                RabbitMQClient.publish_on_commit(
                    Queues.UPDATE_RANKING_SCORE,
                    {"post_id": post_id, "update_type": "react", "is_decrease": False,
                     **({'source_activity_id': new_reaction_id} if entity.type == 'realm' else {})},
                )
                RabbitMQClient.publish_on_commit(
                    Queues.INTERACTION_SCORE_BUMP,
                    {
                        "actor_id": entity.id,
                        "receiver_id": post.entity.id,
                        "action": "LIKE",
                        "is_decrease": False,
                    },
                )
                if post.entity.type == "realm":
                    RabbitMQClient.publish_on_commit(
                        Queues.FOLLOWER_INTERACTION_SCORE_BUMP,
                        {
                            "actor_id": entity.id,
                            "receiver_id": post.entity.id,
                            "action": "LIKE",
                            "is_decrease": False,
                        },
                    )
                RabbitMQClient.publish_on_commit(
                    Queues.BUMP_INTEREST_AFFINITY,
                    {
                        "entity_id": entity.id,
                        # Materialised: the queryset is lazy and on_commit runs
                        # after this block, by which point it would evaluate
                        # against a different connection - or not serialise at all.
                        "interest_ids": list(
                            post.interests.values_list("id", flat=True)
                        ),
                        "action": "LIKE",
                        "is_decrease": False,
                    },
                )

                handled_community = notify_community_activity(
                    post,
                    entity,
                    new_reaction_id,
                    [post.entity_id],
                    is_anonymous=reaction.is_anonymous,
                    verb="reacted to a post",
                    notification_type="post_reaction",
                )
                if not handled_community and post.entity.id != entity.id:
                    # "post" / "moment" / "thought" - a reaction to a moment
                    # or thought notifies as one, and opens it rather than a
                    # post page (the notification's target type says which).
                    kind = _reaction_kind(post)
                    noun = "Scene" if post.content_type == "scene" else kind
                    service = NotificationService()
                    service.add_notification(
                        referenceID=new_reaction_id,
                        referenceStatus=True,
                        toUserID=post.entity.id,
                        fromUserID=entity.id,
                        content_headline=f"{noun.capitalize()} Reaction",
                        content_details=f"{get_entity_display_username(entity)} reacted {emoji.emoji_content} to your {noun}.",
                        type=f"{kind}_reaction",
                        isRead=False,
                        # referenceID is the REACTION id - the thing that was
                        # created - so it cannot open anything. The post is what
                        # the reader wants.
                        target_type=kind,
                        target_id=post.post_id,
                    )

                    sse_sendToUser = post.entity.id
                    sse_sendToDetails = f"{get_entity_display_username(entity)} reacted {emoji.emoji_content} to your {noun}."

                    now = datetime.now()
                    data = {
                        "logType": None,
                        "pod": "podless",
                        "event": "notifications",
                        "message": {
                            "status": True,
                            "auth": True,
                            "message": sse_sendToDetails,
                            "result": "",
                        },
                        "dateTime": now.isoformat(),
                    }

                    RedisPubSubClient.publish_json(f"events_{sse_sendToUser}", data)

                    # Alongside the SSE, not instead of it: the worker only
                    # pushes to devices with no live connection, so the two
                    # never reach the same device. Changing the emoji later
                    # (PUT) deliberately does not push again - the owner was
                    # already told about this reaction.
                    push.send_activity(
                        [post.entity.id],
                        # One push per post per window, whoever reacts: a
                        # trending post would otherwise buzz its owner (and
                        # queue a job) for every single reaction. Keyed on the
                        # post rather than the reactor, so a remove/re-add
                        # can't slip a second one through either.
                        cooldown_key=f"reaction:{post.post_id}",
                        cooldown_seconds=settings.PUSH_REACTION_COOLDOWN_SECONDS,
                        type=f"{kind}_reaction",
                        # Same headline/details the stored notification
                        # carries, so the push and the list can't drift apart.
                        title=f"{noun.capitalize()} Reaction",
                        body=sse_sendToDetails,
                        route=_reaction_push_route(post),
                        image_url=_post_push_image(post),
                        sender_avatar_url=get_entity_profile_picture(entity),
                    )

                return Response(
                    {"message": "Reaction has been added"}, status=status.HTTP_200_OK
                )
        except Exception as e:
            logger.exception("PostReactionsView.post failed")
            return Response({"error": str(e)}, status=500)

    def put(self, request, *args, **kwargs):
        try:
            user = self.request.user
            entity = self.request.entity
            post_id = request.data.get("post_id")
            emoji_id = request.data.get("emoji_id")

            post = Post.objects.get(post_id=post_id)
            new_emoji = Emoji.objects.get(emoji_id=emoji_id)

            refusal = _ephemeral_reaction_refusal(post, entity)
            if refusal is not None:
                return refusal

            with transaction.atomic():
                reaction = Reaction.objects.get(post_id=post, entity=entity)
                old_emoji = reaction.emoji
                reaction.emoji = new_emoji
                reaction.is_anonymous = request_anonymity(
                    request, post, default=reaction.is_anonymous
                )
                reaction.save()

                # Decrement side is tolerant of a missing row: with rows
                # created on demand, "no row" already means zero, so there is
                # nothing to take away.
                old_preview = PreviewCount.objects.filter(
                    post=post, emoji=old_emoji
                ).first()
                if old_preview:
                    old_preview.count = max(old_preview.count - 1, 0)
                    old_preview.save()

                new_preview, _ = PreviewCount.objects.get_or_create(
                    post=post, emoji=new_emoji, defaults={"count": 0}
                )
                new_preview.count += 1
                new_preview.save()

                # A swap moves TWO tallies, which is exactly why the event
                # carries no counts and the client refetches instead.
                publish_post_reaction(
                    post_id, entity, "updated", is_anonymous=reaction.is_anonymous
                )

                handled_community = notify_community_activity(
                    post,
                    entity,
                    reaction.reaction_id,
                    [post.entity_id],
                    is_anonymous=reaction.is_anonymous,
                    verb="changed a reaction",
                    notification_type="post_reaction",
                )
                if not handled_community and post.entity.id != entity.id:
                    # Worded by kind like the add path - a hardcoded "post"
                    # here renamed a moment/thought reaction on every swap.
                    kind = _reaction_kind(post)
                    is_scene = post.content_type == "scene"
                    noun = "Scene" if is_scene else kind
                    service = NotificationService()
                    service.update_content(
                        reaction_id=reaction.reaction_id,
                        new_content=f"{get_entity_display_username(entity)} reacted {new_emoji.emoji_content} to your {noun}.",
                        new_headline="Scene Reaction" if is_scene else None,
                    )

                    sse_sendToUser = post.entity.id
                    sse_sendToDetails = f"{get_entity_display_username(entity)} reacted {new_emoji.emoji_content} to your {noun}."

                    now = datetime.now()
                    data = {
                        "logType": None,
                        "pod": "podless",
                        "event": "notifications",
                        "message": {
                            "status": True,
                            "auth": True,
                            "message": sse_sendToDetails,
                            "result": "",
                        },
                        "dateTime": now.isoformat(),
                    }

                    RedisPubSubClient.publish_json(f"events_{sse_sendToUser}", data)

                return Response(
                    {"message": "Reaction has been updated"}, status=status.HTTP_200_OK
                )
        except Exception as e:
            logger.exception("PostReactionsView.put failed")
            return Response({"error": str(e)}, status=500)

    def delete(self, request, *args, **kwargs):
        try:
            user = self.request.user
            entity = self.request.entity
            post_id = request.data.get("post_id")
            post = Post.objects.get(post_id=post_id)

            with transaction.atomic():
                reaction = Reaction.objects.get(post=post, entity=entity)

                service = NotificationService()
                service.delete_notification_by_reference_id(
                    reaction_id=reaction.reaction_id,
                )

                # See the add path above: the worker owns likes_count.
                RabbitMQClient.publish_on_commit(
                    Queues.UPDATE_RANKING_SCORE,
                    {"post_id": post_id, "update_type": "react", "is_decrease": True},
                )
                RabbitMQClient.publish_on_commit(
                    Queues.INTERACTION_SCORE_BUMP,
                    {
                        "actor_id": entity.id,
                        "receiver_id": post.entity.id,
                        "action": "LIKE",
                        "is_decrease": True,
                    },
                )
                if post.entity.type == "realm":
                    RabbitMQClient.publish_on_commit(
                        Queues.FOLLOWER_INTERACTION_SCORE_BUMP,
                        {
                            "actor_id": entity.id,
                            "receiver_id": post.entity.id,
                            "action": "LIKE",
                            "is_decrease": True,
                        },
                    )
                RabbitMQClient.publish_on_commit(
                    Queues.BUMP_INTEREST_AFFINITY,
                    {
                        "entity_id": entity.id,
                        "interest_ids": list(
                            post.interests.values_list("id", flat=True)
                        ),
                        "action": "LIKE",
                        "is_decrease": True,
                    },
                )

                emoji = reaction.emoji
                reaction.delete()

                preview_count = PreviewCount.objects.filter(
                    post=post, emoji=emoji
                ).first()
                if preview_count:
                    preview_count.count = max(preview_count.count - 1, 0)
                    preview_count.save()

                publish_post_reaction(
                    post_id, entity, "removed", is_anonymous=reaction.is_anonymous
                )

                return Response(
                    {"message": "Reaction has been deleted"}, status=status.HTTP_200_OK
                )
        except Exception as e:
            logger.exception("PostReactionsView.delete failed")
            return Response({"error": str(e)}, status=500)


class ReactionsCountView(CommunityPostAccessMixin, APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, post_id):
        try:
            user = self.request.user
            post = Post.objects.get(post_id=post_id)
            query_set = PreviewCount.objects.filter(post=post)

            serialized_result = PreviewCountSerializer(query_set, many=True)
            return Response(serialized_result.data, status=status.HTTP_200_OK)
        except Exception as e:
            logger.exception("ReactionsCountView.get failed")
            return Response({"error": str(e)}, status=500)


class CommentReactionsView(CommunityPostAccessMixin, APIView):
    """
    Reactions on a comment - PostReactionsView one level down, same verbs and
    same payload keys (`emoji_id` plus `comment_id` where the post view takes
    `post_id`), so the client's reaction flow is identical either side.

    Two deliberate differences from the post version:

    * PostScore is NOT touched. Reacting to a comment is not a reaction to the
      post, and PostScore.likes_count is what the card renders as the post's
      like count - feeding comment reactions into it would inflate a number
      the user can see and cross-check. Ranking is left alone for the same
      reason.
    * CommentPreviewCount rows are created on demand from the start (the post
      side only got there after the seeding was removed).
    """

    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAuthenticated(), RequiresPermission(Permission.COMMENTS_CREATE)()]
        return super().get_permissions()

    def _notify_comment_author(self, comment, entity, emoji, reaction_id, verb):
        """
        Ping the comment's author, unless they are the one reacting.

        `verb` differs only in wording between a new reaction and a changed
        one; the reference id stays the reaction's, so update_content() can
        rewrite the same notification instead of stacking a second.
        """
        if notify_community_activity(
            comment.post,
            entity,
            reaction_id,
            [comment.entity_id],
            is_anonymous=CommentReaction.objects.get(pk=reaction_id).is_anonymous,
            verb="reacted to a comment",
            notification_type="comment_reaction",
            anchor=str(comment.pk),
        ):
            return
        if comment.entity_id == entity.id:
            return

        is_scene = comment.post.content_type == "scene"
        context = " on a Scene" if is_scene else ""
        headline = "Scene Comment Reaction" if is_scene else "Comment Reaction"
        details = (
            f"{get_entity_display_username(entity)} reacted "
            f"{emoji.emoji_content} to your comment{context}."
        )

        service = NotificationService()
        if verb == "updated":
            service.update_content(reaction_id=reaction_id, new_content=details,
                                   new_headline=headline if is_scene else None)
        else:
            service.add_notification(
                referenceID=reaction_id,
                referenceStatus=True,
                toUserID=comment.entity_id,
                fromUserID=entity.id,
                content_headline=headline,
                content_details=details,
                type="comment_reaction",
                isRead=False,
                # Opens the POST, anchored at the comment that was reacted to -
                # referenceID here is the reaction, which addresses neither.
                target_type="post",
                target_id=comment.post_id,
                target_anchor=comment.comment_id,
            )

        RedisPubSubClient.publish_json(
            f"events_{comment.entity_id}",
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

    def post(self, request, *args, **kwargs):
        try:
            user = self.request.user
            entity = self.request.entity
            comment_id = request.data.get("comment_id")
            emoji_id = request.data.get("emoji_id")

            comment = Comment.objects.get(
                comment_id=comment_id, deleted_at__isnull=True
            )
            emoji = Emoji.objects.get(emoji_id=emoji_id)

            new_reaction_id = str(uuid.uuid4())

            with transaction.atomic():
                reaction = CommentReaction.objects.create(
                    reaction_id=new_reaction_id,
                    comment=comment,
                    entity=entity,
                    emoji=emoji,
                    is_anonymous=request_anonymity(request, comment.post),
                )

                preview_count_obj, _ = CommentPreviewCount.objects.get_or_create(
                    comment=comment, emoji=emoji, defaults={"count": 0}
                )
                preview_count_obj.count += 1
                preview_count_obj.save()

                # Published to the POST's channel, like every other activity
                # event - the reader subscribed to a post, not to a comment.
                publish_comment_reaction(
                    comment, entity, "added", is_anonymous=reaction.is_anonymous
                )

                # The reactor is engaging with the comment's AUTHOR, so the
                # interaction bump is between those two entities - not the
                # post's author, who may be someone else entirely.
                if comment.entity_id != entity.id:
                    RabbitMQClient.publish_on_commit(
                        Queues.INTERACTION_SCORE_BUMP,
                        {
                            "actor_id": entity.id,
                            "receiver_id": comment.entity_id,
                            "action": "LIKE",
                            "is_decrease": False,
                        },
                    )

                self._notify_comment_author(
                    comment, entity, emoji, new_reaction_id, "added"
                )

            return Response(
                {"message": "Reaction has been added"}, status=status.HTTP_200_OK
            )
        except Exception as e:
            logger.exception("CommentReactionsView.post failed")
            return Response({"error": str(e)}, status=500)

    def put(self, request, *args, **kwargs):
        try:
            user = self.request.user
            entity = self.request.entity
            comment_id = request.data.get("comment_id")
            emoji_id = request.data.get("emoji_id")

            comment = Comment.objects.get(
                comment_id=comment_id, deleted_at__isnull=True
            )
            new_emoji = Emoji.objects.get(emoji_id=emoji_id)

            with transaction.atomic():
                reaction = CommentReaction.objects.get(comment=comment, entity=entity)
                old_emoji = reaction.emoji
                reaction.emoji = new_emoji
                reaction.is_anonymous = request_anonymity(
                    request, comment.post, default=reaction.is_anonymous
                )
                reaction.save()

                old_preview = CommentPreviewCount.objects.filter(
                    comment=comment, emoji=old_emoji
                ).first()
                if old_preview:
                    old_preview.count = max(old_preview.count - 1, 0)
                    old_preview.save()

                new_preview, _ = CommentPreviewCount.objects.get_or_create(
                    comment=comment, emoji=new_emoji, defaults={"count": 0}
                )
                new_preview.count += 1
                new_preview.save()

                publish_comment_reaction(
                    comment, entity, "updated", is_anonymous=reaction.is_anonymous
                )

                self._notify_comment_author(
                    comment, entity, new_emoji, reaction.reaction_id, "updated"
                )

            return Response(
                {"message": "Reaction has been updated"}, status=status.HTTP_200_OK
            )
        except Exception as e:
            logger.exception("CommentReactionsView.put failed")
            return Response({"error": str(e)}, status=500)

    def delete(self, request, *args, **kwargs):
        try:
            user = self.request.user
            entity = self.request.entity
            comment_id = request.data.get("comment_id")

            comment = Comment.objects.get(comment_id=comment_id)

            with transaction.atomic():
                reaction = CommentReaction.objects.get(comment=comment, entity=entity)

                service = NotificationService()
                service.delete_notification_by_reference_id(
                    reaction_id=reaction.reaction_id,
                )

                if comment.entity_id != entity.id:
                    RabbitMQClient.publish_on_commit(
                        Queues.INTERACTION_SCORE_BUMP,
                        {
                            "actor_id": entity.id,
                            "receiver_id": comment.entity_id,
                            "action": "LIKE",
                            "is_decrease": True,
                        },
                    )

                emoji = reaction.emoji
                reaction.delete()

                preview_count = CommentPreviewCount.objects.filter(
                    comment=comment, emoji=emoji
                ).first()
                if preview_count:
                    preview_count.count = max(preview_count.count - 1, 0)
                    preview_count.save()

                publish_comment_reaction(
                    comment, entity, "removed", is_anonymous=reaction.is_anonymous
                )

            return Response(
                {"message": "Reaction has been deleted"}, status=status.HTTP_200_OK
            )
        except Exception as e:
            logger.exception("CommentReactionsView.delete failed")
            return Response({"error": str(e)}, status=500)


class CommentReactionsCountView(CommunityPostAccessMixin, APIView):
    """ReactionsCountView for a comment - the tallies behind its reaction row."""

    permission_classes = [IsAuthenticated]

    def get(self, request, comment_id):
        try:
            user = self.request.user
            comment = Comment.objects.get(comment_id=comment_id)
            query_set = CommentPreviewCount.objects.filter(comment=comment)

            serialized_result = CommentPreviewCountSerializer(query_set, many=True)
            return Response(serialized_result.data, status=status.HTTP_200_OK)
        except Exception as e:
            logger.exception("CommentReactionsCountView.get failed")
            return Response({"error": str(e)}, status=500)


class ActivityCountView(CommunityPostAccessMixin, APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            user = self.request.user
            post_id = request.GET.get("post_id")
            count_type = request.GET.get("count_type")
            post = Post.objects.get(post_id=post_id)
            # query_set = ActivityCount.objects.filter(post=post, count_type=count_type)
            reaction_ranking = PostScore.objects.get(post=post)

            # serialized_result = ActivityCountSerializer(query_set, many=True)
            serialized_result = PostScoreSerializer(reaction_ranking, many=True)
            return Response(serialized_result.data, status=status.HTTP_200_OK)
        except Exception as e:
            logger.exception("ActivityCountView.get failed")
            return Response({"error": str(e)}, status=500)


class CommentsView(CommunityPostAccessMixin, APIView):
    # permission_classes = [IsAuthenticated]
    pagination_class = Pagination

    def get_permissions(self):
        if self.request.method in ["GET"]:
            return [AllowAny()]
        if self.request.method == "POST":
            return [IsAuthenticated(), RequiresPermission(Permission.COMMENTS_CREATE)()]
        return super().get_permissions()

    def get_authenticators(self):
        """
        VIEW LEVEL FIX: If a guest visits without an 'x-access-token' header,
        completely strip the authentication class out of this execution thread.
        This stops the custom backend from throwing "Token not defined" errors!
        """
        if self.request.method in ["GET"]:
            token = self.request.headers.get("x-access-token")
            if not token:
                return ()  # Returns an empty tuple, bypassing your custom backend entirely for guests!

        return super().get_authenticators()

    @staticmethod
    def _with_reactions(queryset, entity):
        """
        Attach each comment's reaction tallies and the viewer's own reaction,
        the same two things PostSerializer gets for a post.

        `preview` is prefetched rather than joined so a comment with several
        emoji tallies doesn't fan the page out into duplicate rows. The
        entity_reaction subquery is skipped entirely for guests - this GET is
        AllowAny, so `entity` is None for them and there is no "your reaction"
        to look up.
        """
        queryset = queryset.prefetch_related("preview")

        if entity is None:
            return queryset

        return queryset.annotate(
            **viewer_reaction_identity_annotations(entity, comment=True),
            entity_reaction=Coalesce(
                Subquery(
                    CommentReaction.objects.filter(
                        comment=OuterRef("pk"), entity=entity
                    ).values("emoji_id")[:1]
                ),
                Value(None),
                # On the Coalesce, not on the Value: the subquery resolves to
                # the FK field while a typed Value resolves to CharField, and
                # Django refuses to infer an output_field from the two
                # ("mixed types: ForeignKey, CharField"). Emoji's pk IS a
                # CharField, so naming it here is just making that explicit.
                output_field=CharField(),
            ),
        )

    def get(self, request):
        try:
            user = self.request.user
            entity = getattr(self.request, "entity", None)
            post_id = request.GET.get("post_id")
            parent_id = request.GET.get("parent_id")

            post = Post.objects.get(post_id=post_id)

            # Comments inherit the post's audience - otherwise a restricted
            # post's discussion (including who engaged with it) stays
            # readable to anyone holding the post id.
            if not can_view_post(post, entity):
                return Response(
                    {"message": "Post not available"},
                    status=status.HTTP_404_NOT_FOUND,
                )

            if parent_id:
                comment = Comment.objects.get(comment_id=parent_id)
                queryset = self._with_reactions(
                    # Soft-deleted comments are excluded: delete() below only
                    # stamps deleted_at, so without this a deleted comment
                    # came straight back on the next fetch.
                    Comment.objects.filter(
                        post=post, parent_comment=comment, deleted_at__isnull=True
                    ).select_related("entity"),
                    entity,
                ).order_by("created_at")

                paginator = self.pagination_class()
                paginated_queryset = paginator.paginate_queryset(
                    queryset, request, view=self
                )

                serialized_result = CommentSerializer(
                    paginated_queryset, many=True, context={"request": request}
                )
                data = paginator.get_paginated_response(serialized_result.data)

                return data
            else:
                queryset = (
                    self._with_reactions(
                        # Same soft-delete exclusion as the replies branch above.
                        Comment.objects.filter(
                            post=post, parent_comment=None, deleted_at__isnull=True
                        ).select_related("entity"),
                        entity,
                    )
                    # Drives the "View N replies" affordance, so the client
                    # knows a thread HAS children without fetching them. The
                    # filter matches the replies branch above (soft-deleted
                    # replies are not returned, so they must not be counted
                    # either) - a plain Count("replies") would promise replies
                    # that then come back as an empty page.
                    #
                    # distinct=True matters more now: `preview` is prefetched
                    # rather than joined, but any future join here would
                    # otherwise multiply this count.
                    .annotate(
                        reply_count=Count(
                            "replies",
                            filter=Q(replies__deleted_at__isnull=True),
                            distinct=True,
                        )
                    )
                    .order_by("created_at")
                )
                paginator = self.pagination_class()
                paginated_queryset = paginator.paginate_queryset(
                    queryset, request, view=self
                )

                serialized_result = CommentSerializer(
                    paginated_queryset, many=True, context={"request": request}
                )
                data = paginator.get_paginated_response(serialized_result.data)

                return data
        except Exception as e:
            logger.exception("CommentsView.get failed")
            return Response({"error": str(e)}, status=500)

    def post(self, request):
        try:
            user = self.request.user
            entity = getattr(self.request, "entity", None)
            post_id = request.data.get("post_id")
            parent_id = request.data.get("parent_id")
            new_comment = request.data.get("new_comment")
            new_attachment = request.data.get("new_attachment")

            post = Post.objects.get(post_id=post_id)

            # Gone from every screen, so nothing to comment on - and a comment
            # would still notify its author about a post they deleted.
            if post.deleted_at is not None:
                return Response(
                    {"status": False, "message": "This post is not available"},
                    status=status.HTTP_404_NOT_FOUND,
                )

            # `or ""` because text is nullable: an attachment-only comment
            # legitimately sends no text, and .strip() on None is a 500.
            if (new_comment or "").strip() == "" and new_attachment is None:
                raise ValueError("No comment to save.")

            # `replied_to` is the comment the user actually aimed at;
            # `parent_comment` is where the new row is stored. They differ only
            # when replying to a REPLY: threads are flattened to two levels, so
            # the row re-parents to that reply's top-level ancestor rather than
            # nesting a third time. The thread then stays one paginated list
            # per top-level comment, and a soft-deleted middle comment cannot
            # strand grandchildren with no reachable parent.
            replied_to = None
            parent_comment = None
            if parent_id:
                replied_to = Comment.objects.select_related(
                    "entity", "parent_comment"
                ).get(comment_id=parent_id)
                parent_comment = replied_to.parent_comment or replied_to

            # A mention IS the text (see services/comment_mentions.py) - the
            # text is parsed for "@handle" purely to send the notification,
            # and nothing about the parse is stored. The text itself is never
            # rewritten here: when a reply gets flattened, it is the CLIENT
            # that pre-fills "@handle " in the compose box, exactly as the
            # messenger does. The person actually replied to is notified
            # either way by the "Replied Comment" branch below.
            mention_entities = resolve_mentioned_entities(new_comment, entity)

            # An attached file must be the commenter's own finished comment
            # upload. Only the attachment - links in the text are untouched.
            try:
                own_upload = resolve_comment_upload(new_attachment, user.id)
                assert_anonymous_upload(
                    own_upload, post, is_anonymous=request_anonymity(request, post)
                )
            except UploadRejected as rejected:
                return Response({"error": str(rejected)}, status=400)

            with transaction.atomic():
                new_comment_id = str(uuid.uuid4())
                comment = Comment.objects.create(
                    comment_id=new_comment_id,
                    parent_comment=parent_comment,
                    post=post,
                    text=new_comment,
                    attachment=new_attachment,
                    entity=entity,
                    is_anonymous=request_anonymity(request, post),
                )
                transaction.on_commit(
                    lambda: attach_upload(own_upload, "comment", new_comment_id)
                )

                # Wakes any comment section currently open on this post, on
                # ANY client. Distinct from the notifications published
                # further down: those reach the post's author and the person
                # replied to wherever they are, this reaches whoever happens
                # to be reading the post right now - including people the
                # comment concerns not at all.
                #
                # Carries ids only; the receiver refetches through the GET
                # above, which enforces can_view_post. Deferred to commit by
                # publish_post_activity, so that refetch sees this row.
                publish_comment_created(comment, entity)

                # comments_count is the worker's to move, same as likes_count.
                RabbitMQClient.publish_on_commit(
                    Queues.UPDATE_RANKING_SCORE,
                    {
                        "post_id": post_id,
                        "update_type": "comment",
                        "is_decrease": False,
                        **({'source_activity_id': new_comment_id} if entity.type == 'realm' else {}),
                    },
                )
                RabbitMQClient.publish_on_commit(
                    Queues.BUMP_INTEREST_AFFINITY,
                    {
                        "entity_id": entity.id,
                        "interest_ids": list(
                            post.interests.values_list("id", flat=True)
                        ),
                        "action": "COMMENT",
                        "is_decrease": False,
                    },
                )

                # Moderation and interest tagging for the comment itself.
                # No-ops when the moderation service is offline - its scour
                # picks the comment up later - so commenting never waits on it
                # and never fails because of it.
                queue_comment(comment)

                # Hashtags, however, do NOT wait on that service. They need no
                # model to read, so they are resolved here and linked to the
                # parent post immediately - the author sees their tag land.
                #
                # Deliberately after the affinity publish above, which captures
                # the post's interests as they stood BEFORE this comment. A
                # hashtag introduced by this very comment should not also bump
                # its author for having engaged with the topic they just
                # invented. Links only - all scoring stays with the moderation
                # sink, which is the single writer for it and reaches this
                # comment by queue or by scour either way.
                save_comment_hashtags(comment)

                # Entities already pinged for THIS comment, so a mention does
                # not arrive as a second notification for the same event.
                notified_ids = []

                community_notice = notify_community_activity(
                    post,
                    entity,
                    new_comment_id,
                    [replied_to.entity_id if replied_to else post.entity_id],
                    is_anonymous=comment.is_anonymous,
                    verb="replied to a comment"
                    if replied_to
                    else "commented on a post",
                    anchor=str(comment.pk),
                    notification_type="post_comment",
                    headline="Replied Comment" if replied_to else "Post Comment",
                )
                if community_notice:
                    notify_comment_mentions(
                        comment,
                        entity,
                        mention_entities,
                        [replied_to.entity_id if replied_to else post.entity_id],
                    )
                    return Response("OK", status=status.HTTP_200_OK)

                is_scene = post.content_type == "scene"
                if replied_to is not None:
                    # `or ""` guards an attachment-only parent, whose text is
                    # None - len(None) used to 500 the whole reply.
                    parent_text = replied_to.text or ""
                    truncated_comment = (
                        (parent_text[:30] + "...")
                        if len(parent_text) > 30
                        else parent_text
                    )

                    if replied_to.entity != entity and post.entity != entity:
                        reply_headline = "Scene Comment Reply" if is_scene else "Replied Comment"
                        reply_context = "comment on a Scene" if is_scene else "comment"
                        reply_text = (
                            f"{get_entity_display_username(entity)} replied to your "
                            f'{reply_context} "{truncated_comment}"'
                        )
                        service = NotificationService()
                        service.add_notification(
                            referenceID=new_comment_id,
                            # Opens the post at the REPLY, which is the new
                            # thing to read - referenceID is that comment's id
                            # but says nothing about which post it lives on.
                            target_type="post",
                            target_id=post.post_id,
                            target_anchor=new_comment_id,
                            referenceStatus=True,
                            toUserID=replied_to.entity.id,
                            fromUserID=entity.id,
                            content_headline=reply_headline,
                            content_details=reply_text,
                            type="post_comment",
                            isRead=False,
                        )

                        now = datetime.now()
                        data = {
                            "logType": None,
                            "pod": "podless",
                            "event": "notifications",
                            "message": {
                                "status": True,
                                "auth": True,
                                "message": reply_text,
                                "result": "",
                            },
                            "dateTime": now.isoformat(),
                        }

                        RedisPubSubClient.publish_json(
                            f"events_{replied_to.entity.id}", data
                        )

                        # No cooldown: a reply is addressed to one person
                        # about their own comment, not a function of how
                        # popular the post is.
                        push.send_activity(
                            [replied_to.entity.id],
                            type="comment_reply",
                            title=reply_headline,
                            body=reply_text,
                            route=comment_push_route(post.post_id, new_comment_id),
                            image_url=_post_push_image(post),
                            sender_avatar_url=get_entity_profile_picture(entity),
                        )
                        notified_ids.append(replied_to.entity.id)

                else:
                    if post.entity != entity:
                        noun = "Scene" if is_scene else "post"
                        headline = f"{noun.capitalize()} Comment"
                        details = f"{get_entity_display_username(entity)} commented on your {noun}."
                        service = NotificationService()
                        service.add_notification(
                            referenceID=new_comment_id,
                            # Same as the reply case above: the post, anchored
                            # at the new comment.
                            target_type="post",
                            target_id=post.post_id,
                            target_anchor=new_comment_id,
                            referenceStatus=True,
                            toUserID=post.entity.id,
                            fromUserID=entity.id,
                            content_headline=headline,
                            content_details=details,
                            type="post_comment",
                            isRead=False,
                        )

                        now = datetime.now()
                        data = {
                            "logType": None,
                            "pod": "podless",
                            "event": "notifications",
                            "message": {
                                "status": True,
                                "auth": True,
                                "message": details,
                                "result": "",
                            },
                            "dateTime": now.isoformat(),
                        }

                        RedisPubSubClient.publish_json(f"events_{post.entity.id}", data)

                        # One push per post per window, whoever comments: the
                        # post owner's count grows with the post's reach. Its
                        # own key, so a recent reaction push can't swallow the
                        # first comment's.
                        push.send_activity(
                            [post.entity.id],
                            cooldown_key=f"comment:{post.post_id}",
                            cooldown_seconds=settings.PUSH_COMMENT_COOLDOWN_SECONDS,
                            type="post_comment",
                            title=headline,
                            body=details,
                            route=comment_push_route(post.post_id, new_comment_id),
                            image_url=_post_push_image(post),
                            sender_avatar_url=get_entity_profile_picture(entity),
                        )
                        notified_ids.append(post.entity.id)

                notify_comment_mentions(comment, entity, mention_entities, notified_ids)

            return Response("OK", status=status.HTTP_200_OK)
        except Exception as e:
            if isinstance(e, APIException):
                raise
            logger.exception("CommentsView.post failed")
            return Response({"error": str(e)}, status=500)

    def put(self, request):
        try:
            user = self.request.user
            entity = getattr(self.request, "entity", None)
            comment_id = request.data.get("comment_id")
            updated_comment = request.data.get("updated_comment")

            with transaction.atomic():
                current_comment = Comment.objects.get(comment_id=comment_id)
                assert_owns(request, current_comment)

                if (
                    updated_comment or ""
                ).strip() == "" and current_comment.attachment is None:
                    raise ValueError("No comment to save.")

                # Handles the text ALREADY had, captured before the edit is
                # applied. An edit only notifies people the edit newly names -
                # fixing a typo must not re-ping everyone in the comment.
                previous_handles = set(extract_mention_handles(current_comment.text))

                current_comment.text = updated_comment
                current_comment.updated_at = now()
                current_comment.save()

                newly_mentioned = [
                    mentioned
                    for mentioned in resolve_mentioned_entities(updated_comment, entity)
                    if get_entity_profile_path(mentioned).lower()
                    not in previous_handles
                ]
                notify_comment_mentions(current_comment, entity, newly_mentioned)

            return Response("OK", status=status.HTTP_200_OK)
        except PermissionDenied:
            raise
        except Exception as e:
            logger.exception("CommentsView.put failed")
            return Response({"error": str(e)}, status=500)

    def delete(self, request):
        try:
            user = self.request.user
            entity = self.request.entity
            comment_id = request.data.get("comment_id")

            with transaction.atomic():
                current_comment = Comment.objects.get(comment_id=comment_id)
                assert_owns(request, current_comment)

                deleted_at = now()
                current_comment.deleted_at = deleted_at
                current_comment.deleted_by = entity
                current_comment.save()

                # Deleting a top-level comment takes its thread with it.
                # Replies are only reachable through their parent (the GET
                # needs a parent_id, and the top-level list excludes deleted
                # rows), so leaving them alive just hides them forever while
                # they keep counting toward the post's comment total.
                #
                # Ids are collected BEFORE the cascade: .update() reports how
                # many rows it touched, not which, and afterwards the filter
                # no longer matches them.
                deleted_ids = [current_comment.comment_id]
                if current_comment.parent_comment_id is None:
                    reply_ids = list(
                        current_comment.replies.filter(
                            deleted_at__isnull=True
                        ).values_list("comment_id", flat=True)
                    )
                    if reply_ids:
                        Comment.objects.filter(comment_id__in=reply_ids).update(
                            deleted_at=deleted_at, deleted_by=entity
                        )
                        deleted_ids.extend(reply_ids)

                publish_media_release(comment_items(deleted_ids))

                # post() counts EVERY comment, replies included, so removal has
                # to give back the same amount - the whole thread, not just the
                # row that was clicked. Without this the post's comment count
                # only ever grew.
                #
                # One message PER deleted row, not one for the thread: the
                # worker's handler moves comments_count by exactly one per
                # message, so a single publish would return 1 where the bulk
                # decrement this replaces returned len(deleted_ids).
                for _ in deleted_ids:
                    RabbitMQClient.publish_on_commit(
                        Queues.UPDATE_RANKING_SCORE,
                        {
                            "post_id": current_comment.post_id,
                            "update_type": "comment",
                            "is_decrease": True,
                        },
                    )

            # Deliberately AFTER the atomic block: Mongo is not part of the
            # Postgres transaction, so doing this inside would leave the
            # notifications gone but the comment restored if the transaction
            # rolled back. Same treatment a removed reaction gets - every
            # comment notification (post comment, reply, mention) carries its
            # comment_id as referenceID, so the whole thread's worth goes in
            # one call.
            service = NotificationService()
            notified_entities = service.delete_notifications_by_reference_ids(
                deleted_ids
            )

            # Tell anyone holding a now-stale list to refetch, otherwise the
            # notification sits on their screen pointing at a deleted comment
            # until they reload the app themselves.
            for notified_entity_id in notified_entities:
                RedisPubSubClient.publish_json(
                    f"events_{notified_entity_id}",
                    {
                        "logType": None,
                        "pod": "podless",
                        "event": "notifications_reload",
                        "message": {
                            "status": True,
                            "auth": True,
                            "message": "",
                            "result": "",
                        },
                        "dateTime": datetime.now().isoformat(),
                    },
                )

            return Response("OK", status=status.HTTP_200_OK)
        except PermissionDenied:
            raise
        except Exception as e:
            logger.exception("CommentsView.delete failed")
            return Response({"error": str(e)}, status=500)


class PostSaveView(CommunityPostAccessMixin, APIView):
    permission_classes = [IsAuthenticated]
    pagination_class = Pagination

    def get(self, request):
        try:
            user = self.request.user
            entity = self.request.entity

            post_save_query = (
                PostSave.objects.select_related("post")
                .filter(
                    live_kinds_filter(SAVED_KINDS, prefix="post__"),
                    post_id__in=Post.objects.filter(
                        visible_posts_filter(entity)
                    ).values("pk"),
                    entity=entity,
                    post__deleted_at=None,
                )
                .order_by("-saved_at")
            )

            paginator = self.pagination_class()
            paginated_queryset = paginator.paginate_queryset(
                post_save_query, request, view=self
            )

            serialized_result = PostSaveSerializer(
                paginated_queryset, many=True, context={"request": request}
            )
            data = paginator.get_paginated_response(serialized_result.data)

            return data
        except Exception as e:
            logger.exception("PostSaveView.get failed")
            return Response({"error": str(e)}, status=500)

    def post(self, request):
        try:
            user = self.request.user
            entity = self.request.entity
            post_id = request.data.get("post_id")

            current_post = get_object_or_404(Post, post_id=post_id)
            new_save_query = PostSave.objects.create(post=current_post, entity=entity)

            return Response(
                {
                    "status": True,
                    "message": "Post has been saved",
                    "save_id": new_save_query.id,
                },
                status=200,
            )
        except Exception as e:
            logger.exception("PostSaveView.post failed")
            return Response({"error": str(e)}, status=500)

    def delete(self, request):
        try:
            user = self.request.user
            entity = self.request.entity
            post_id = request.data.get("post_id")

            current_post = get_object_or_404(Post, post_id=post_id)
            PostSave.objects.filter(post=current_post, entity=entity).delete()

            return Response(
                {"status": True, "message": "Post has been unsaved"},
                status=200,
            )
        except Exception as e:
            logger.exception("PostSaveView.delete failed")
            return Response({"error": str(e)}, status=500)


class PostTagView(CommunityPostAccessMixin, APIView):
    """
    DELETE {post_id, entity_id} - takes one tag off a post.

    Two can: the TAGGED entity removing itself - the privacy case, and the post
    then leaves its profile, which lists the posts it is tagged in - and the
    post's AUTHOR removing anyone it tagged. Acting as a page counts as that
    page, as everywhere request.entity is read.

    Answers with the tags that remain, in the post payload's own `tagging`
    shape, so a client redraws "is with ..." without refetching the post.
    """

    permission_classes = [IsAuthenticated]

    def delete(self, request):
        try:
            entity = getattr(request, "entity", None)
            post_id = request.data.get("post_id")
            tagged_id = request.data.get("entity_id")
            if not post_id or not tagged_id:
                return Response(
                    {"status": False, "message": "post_id and entity_id are required"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            post = get_object_or_404(Post, post_id=post_id, deleted_at=None)
            acting = str(getattr(entity, "id", ""))
            if not acting or acting not in (str(post.entity_id), str(tagged_id)):
                raise PermissionDenied(
                    "Only the post's author or the tagged entity can remove this tag."
                )

            with transaction.atomic():
                assert_removable_tag(post, tagged_id)
                PostTag.objects.filter(post=post, entity_id=tagged_id).delete()
                remaining = PostTag.objects.filter(post=post).select_related("entity")
                # is_tagged is what the worker and the feed read; a post with
                # no tags left must stop claiming to have any.
                if post.is_tagged and not remaining.exists():
                    Post.objects.filter(post_id=post.post_id).update(is_tagged=False)

            return Response(
                {
                    "status": True,
                    "data": PostTagSerializer(
                        remaining, many=True, context={"request": request}
                    ).data,
                },
                status=status.HTTP_200_OK,
            )
        except (APIException, Http404):
            raise
        except Exception as e:
            logger.exception("PostTagView.delete failed")
            return Response(
                {"status": False, "message": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


def _empty_preview(status_value="failed"):
    return {
        "url": None,
        "resolved_url": None,
        "title": None,
        "description": None,
        "image": None,
        "site_name": None,
        "favicon": None,
        "status": status_value,
    }


class LinkPreviewView(APIView):
    """
    Resolves a link-preview card for a URL. Two callers, one contract:
    (a) the webapp, authenticated as a normal end user, calling live while a
    user composes a chat message / comment / post caption / diary entry;
    (b) the Node chat server, calling server-to-server with the shared
    X-Internal-Service-Secret header (see AllowsInternalService) after a
    message is saved. Accepts either an already-extracted {"url": "..."}
    (what the webapp's composers know) or raw {"text": "..."} (what Node
    sends - Django owns URL-extraction so that logic lives in exactly one
    place). Always 200 on a well-formed request; a failed unfurl is a
    legitimate result (status: "failed"), not a client error.
    """

    permission_classes = [AllowsInternalService]

    def get_authenticators(self):
        """
        Same guest-safe pattern as CommentsView: the custom auth backend
        raises PermissionDenied outright when there's no 'origin'/'x-nonce'
        header, which real end-user requests always send but the internal-
        service caller (Node) never does. Only run it when an end-user
        token is actually present - the internal-service path is gated by
        AllowsInternalService's header check instead, not by request.user.
        """
        if not self.request.headers.get("x-access-token"):
            return ()
        return super().get_authenticators()

    def post(self, request):
        try:
            url = request.data.get("url")
            text = request.data.get("text")
            is_end_user = bool(request.user and request.user.is_authenticated)
            force_refresh = is_end_user and bool(request.data.get("force_refresh"))

            if not url and not text:
                return Response(
                    {"error": "Provide either 'url' or 'text'."}, status=400
                )

            if not url:
                url = extract_first_url(text)

            if not url:
                return Response(_empty_preview(), status=200)

            result = get_preview(url, force_refresh=force_refresh)

            return Response(result or _empty_preview(), status=200)
        except Exception as e:
            logger.exception("LinkPreviewView.post failed")
            return Response({"error": str(e)}, status=500)


class LinkPreviewImageProxyView(APIView):
    """
    Streams a preview thumbnail/favicon through Django rather than letting
    the browser hotlink the original third-party URL directly - avoids
    leaking viewers' IPs to arbitrary sites on every render and avoids
    mixed-content issues. Goes through the same SSRF guard as the metadata
    fetch (services.link_preview.fetch_image), just with an image
    content-type allowlist instead of text/html.

    Deliberately AllowAny/no auth: this is loaded via plain <img src="...">
    tags in the browser, which cannot attach the x-access-token or
    X-Internal-Service-Secret headers LinkPreviewView otherwise requires.
    The SSRF guard (fetch_image) is the real protection here, not auth -
    same trust model as any public image CDN. This does mean the endpoint
    can be used by anyone to make Django fetch an arbitrary public image
    URL through it; no rate limiting exists yet (matches the rest of this
    codebase, see LinkPreviewView's docstring/plan notes) - worth adding
    a per-IP throttle as a fast-follow.
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        url = request.GET.get("url")
        if not url:
            return HttpResponse(status=400)

        result = fetch_image(url)
        if result is None:
            return HttpResponse(status=404)

        body, content_type = result
        response = HttpResponse(body, content_type=content_type)
        response["Cache-Control"] = "public, max-age=86400"
        return response


class NewsfeedPostSearchView(APIView):
    """
    Content search for the redesigned Search page - NEW endpoint, versioned
    v2 alongside the entity search v2 family. Nothing searched post captions
    before this, and the live mobile app pins every pre-existing newsfeed
    route, so this is purely additive.

    GET /api/newsfeed/search/v2/posts/<query>/?page=&page_size=

    Paginated (drives the Content "See all" infinite scroll). Results are
    RANKED - PostScore.ranking_score DESC then recency - so relevant posts
    land on top rather than plain newest-first. Queryset + card shape live
    in services/post_search.py because the entity app's search overview
    endpoint reuses them for the page-init call.
    """

    permission_classes = [IsAuthenticated]
    pagination_class = Pagination

    def get(self, request, query):
        entity = self.request.entity
        try:
            from .services.post_search import (
                build_post_search_queryset,
                serialize_post_hit,
            )

            blocked_ids = get_blocked_account_ids(entity)
            queryset = build_post_search_queryset(entity, query, blocked_ids)

            paginator = self.pagination_class()
            page = paginator.paginate_queryset(queryset, request, view=self)
            return paginator.get_paginated_response(
                [serialize_post_hit(post, entity) for post in page]
            )
        except Exception as e:
            logger.exception("NewsfeedPostSearchView.get failed")
            return Response(str(e), status=status.HTTP_500_INTERNAL_SERVER_ERROR)
