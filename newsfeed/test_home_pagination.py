from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIRequestFactory, force_authenticate

from entity.models import Entity
from newsfeed.models import Post, PostScore
from newsfeed.views import NewsfeedView
from user.models import Account


class HomePaginationTests(TestCase):
    def setUp(self):
        self.viewer = Entity.objects.create(id="viewer", type="user")
        self.author = Entity.objects.create(id="author", type="user")
        self.account = Account.objects.bulk_create([
            Account(entity=self.viewer, username="viewer", email="viewer@example.test")
        ])[0]
        self.friends = ["a-hidden", "b-hidden", "c-friend", "d-friend", "e-shared", "f-friend"]
        self.trending = ["e-shared", "g-trending", "h-trending"]
        Post.objects.bulk_create([
            Post(post_id=pid, entity=self.author,
                 privacy_status="private" if pid.endswith("hidden") else "public")
            for pid in sorted(set(self.friends + self.trending))
        ])
        self.enterContext(patch("newsfeed.views.fetch_friends_posts", side_effect=self.friend_batch))
        self.read_trending = self.enterContext(patch("newsfeed.views.fetch_trending_posts", side_effect=self.trending_batch))
        self.enterContext(patch("newsfeed.views.resolved_interest_categories", return_value=["global"]))
        self.enterContext(patch("newsfeed.views.ConnectionHelpers.get_connections", return_value=[]))
        self.enterContext(patch("newsfeed.views.RedisPubSubClient.get_and_toggle_feed_mode", return_value="friends"))
        self.queue_views = self.enterContext(patch("newsfeed.views.RabbitMQClient.publish_on_commit"))
        self.addCleanup(cache.clear)

    def friend_batch(self, entity_id, size, *, after=None):
        return {pid: ("fanout", None) for pid in
                [pid for pid in self.friends if after is None or pid > after][:int(size)]}

    def trending_batch(self, entity_id, size, candidate_limit, categories):
        return self.trending[:int(size)]

    def feed(self, cursor=None, *, entity=None, viewcache=None, cursor_mode=True, page_size=2):
        query = f"page_size={page_size}"
        if cursor_mode:
            query += "&pagination=cursor"
        if cursor is not None:
            query += f"&cursor={cursor}"
        request = APIRequestFactory().post(
            f"/api/newsfeed/default/?{query}", {"viewcache": viewcache or []}, format="json",
        )
        request.entity = entity or self.viewer
        force_authenticate(request, user=self.account)
        return NewsfeedView.as_view()(request)

    def ids(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        return [row["post_id"] for row in response.data["results"]]

    def test_scans_filtered_candidates_and_advances_without_duplicates(self):
        first = self.feed()
        self.assertEqual(self.ids(first), ["c-friend", "e-shared"])
        self.assertIsInstance(first.data["next"], str)

        second = self.feed(first.data["next"])
        self.assertEqual(self.ids(second), ["g-trending", "h-trending"])
        self.assertIsInstance(second.data["next"], str)

        third = self.feed(second.data["next"])
        self.assertEqual(self.ids(third), ["d-friend", "f-friend"])
        self.assertIsNone(third.data["next"])
        self.assertEqual(self.ids(self.feed(first.data["next"])), self.ids(second))
        self.assertEqual(self.ids(self.feed()), self.ids(first))

    def test_full_friends_page_and_lookahead_use_one_hydration_and_no_trending_read(self):
        self.friends = ["c-friend", "d-friend", "e-shared", "f-friend"]
        with CaptureQueriesContext(connection) as cursor_queries:
            with patch.object(NewsfeedView, "_home_cards", wraps=NewsfeedView._home_cards) as hydrate:
                response = self.feed()
        with CaptureQueriesContext(connection) as legacy_queries:
            self.ids(self.feed(cursor_mode=False))
        self.assertEqual(self.ids(response), ["c-friend", "d-friend"])
        self.assertIsInstance(response.data["next"], str)
        self.assertEqual(hydrate.call_count, 1)
        self.assertLessEqual(len(cursor_queries), len(legacy_queries))
        self.read_trending.assert_not_called()

    def test_rechecks_visibility_and_only_advertises_eligible_posts(self):
        first = self.feed()
        Post.objects.filter(post_id__in=["c-friend", "d-friend", "f-friend"]).update(privacy_status="private")
        second = self.feed(first.data["next"])
        self.assertEqual(self.ids(second), ["g-trending", "h-trending"])
        self.assertIsNone(second.data["next"])

    def test_ranks_cards_on_each_page(self):
        PostScore.objects.bulk_create([
            PostScore(post_id="c-friend", ranking_score=1),
            PostScore(post_id="e-shared", ranking_score=3),
        ])
        self.assertEqual(self.ids(self.feed()), ["e-shared", "c-friend"])

    def test_cursor_is_scoped_to_the_acting_entity_and_can_expire(self):
        cursor = self.feed().data["next"]
        self.assertIsInstance(cursor, str)
        self.assertEqual(self.feed(cursor, entity=self.author).status_code, 410)
        cache.clear()
        self.assertEqual(self.feed(cursor).status_code, 410)

    def test_blank_feed_has_no_continuation(self):
        self.friends = ["a-hidden", "b-hidden"]
        self.trending = []
        response = self.feed()
        self.assertEqual(self.ids(response), [])
        self.assertIsNone(response.data["next"])

    def test_sparse_candidates_are_checked_in_batches_even_with_a_small_page(self):
        hidden = [f"{i:02d}-hidden" for i in range(80)]
        Post.objects.bulk_create([
            Post(post_id=pid, entity=self.author, privacy_status="private") for pid in hidden
        ])
        self.friends = [*hidden, "c-friend", "d-friend"]
        self.trending = []
        with patch.object(NewsfeedView, "_home_cards", wraps=NewsfeedView._home_cards) as hydrate:
            response = self.feed(page_size=1)
        self.assertEqual(self.ids(response), ["c-friend"])
        self.assertIsInstance(response.data["next"], str)
        self.assertLess(hydrate.call_count, 10)

    def test_rejected_cursor_does_not_submit_cached_views(self):
        cursor = self.feed().data["next"]
        cache.clear()
        views = [{"post_id": "c-friend", "duration": 1}]
        self.assertEqual(self.feed(cursor, viewcache=views).status_code, 410)
        self.queue_views.assert_not_called()
        self.assertEqual(self.feed(viewcache=views).status_code, 200)
        self.assertEqual(self.queue_views.call_args.args[1]["view_cache"], views)

    def test_legacy_requests_keep_the_boolean_continuation(self):
        with patch("newsfeed.views.fetch_friends_posts",
                   return_value={"c-friend": ("fanout", None), "d-friend": ("fanout", None)}):
            response = self.feed(cursor_mode=False)
        self.assertCountEqual(self.ids(response), ["c-friend", "d-friend"])
        self.assertIs(response.data["next"], True)
