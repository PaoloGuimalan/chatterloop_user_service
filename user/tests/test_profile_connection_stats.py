from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from community.views import FollowRealmView
from entity.models import Connection, Entity, Follow
from user.models import Account
from user.views import UserAuthentication


class ProfileConnectionStatsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = cls.create_account("stats_owner", connection_count=12)
        cls.viewer = cls.create_account("stats_viewer")
        mutual = cls.create_account("stats_mutual")
        pending = cls.create_account("stats_pending")
        Follow.objects.create(follower=cls.viewer.entity, followee=cls.owner.entity)
        Follow.objects.create(
            follower=pending.entity, followee=cls.owner.entity, status=False
        )

        Connection.objects.bulk_create(
            [
                Connection(
                    action_by=source.entity,
                    involved_entity=target.entity,
                    connection_id=f"{pair}-stats",
                    status=accepted,
                    type="single",
                )
                for pair, first, second, accepted in [
                    ("owner-mutual", cls.owner, mutual, True),
                    ("viewer-mutual", cls.viewer, mutual, True),
                    ("owner-pending", cls.owner, pending, True),
                    ("viewer-pending", cls.viewer, pending, False),
                ]
                for source, target in [(first, second), (second, first)]
            ]
        )

    @staticmethod
    def create_account(username, **fields):
        return Account.objects.create(
            entity=Entity.objects.create(type="user"),
            username=username,
            first_name="Test",
            last_name="Account",
            email=f"{username}@example.com",
            is_active=True,
            is_verified=True,
            **fields,
        )

    def get_profile(self, viewer=None):
        request = APIRequestFactory().get(f"/api/user/auth/{self.owner.username}/")
        if viewer:
            request.entity = viewer.entity
            force_authenticate(request, user=viewer)
        with (
            patch("user.views.save_profile_visit"),
            patch("user.views.RabbitMQClient.publish_on_commit"),
        ):
            response = UserAuthentication.as_view()(
                request, username=self.owner.username
            )
        self.assertEqual(response.status_code, 200)
        return response

    def test_visitor_reads_stored_connection_count_and_approved_relationships(self):
        response = self.get_profile(self.viewer)
        self.assertEqual(
            response.data["data"]["connectionStats"],
            {
                "connectionCount": 12,
                "followerCount": 1,
                "mutualConnectionCount": 1,
            },
        )
        self.assertIn("no-store", response["Cache-Control"])

    def test_owner_has_no_mutual_count(self):
        stats = self.get_profile(self.owner).data["data"]["connectionStats"]
        self.assertIsNone(stats["mutualConnectionCount"])

    def test_signed_out_share_has_no_counts(self):
        self.assertIsNone(self.get_profile().data["data"]["connectionStats"])

    def test_private_profile_requires_accepted_access(self):
        Account.objects.filter(pk=self.owner.pk).update(is_private=True)
        viewer_follow = Follow.objects.filter(
            follower=self.viewer.entity, followee=self.owner.entity
        )
        viewer_follow.update(status=False)
        data = self.get_profile(self.viewer).data["data"]
        self.assertFalse(data["canView"])
        self.assertIsNone(data["connectionStats"])

        viewer_follow.update(status=True)
        approved_data = self.get_profile(self.viewer).data["data"]
        self.assertTrue(approved_data["canView"])
        self.assertEqual(approved_data["connectionStats"]["followerCount"], 1)

    def test_follow_approval_notifies_the_profile_even_if_activity_delivery_fails(self):
        follow = Follow.objects.get(
            follower=self.viewer.entity, followee=self.owner.entity
        )
        Follow.objects.filter(pk=follow.pk).update(status=False)
        request = APIRequestFactory().put(
            "/api/realm/follow/",
            {"entity_id": str(self.viewer.entity_id)},
            format="json",
        )
        request.entity = self.owner.entity
        force_authenticate(request, user=self.owner)

        with (
            patch("community.views.NotificationService") as notifications,
            patch("community.views.publish_profile_relationship_update") as publish,
            self.assertLogs("community.views", level="ERROR"),
        ):
            notifications.return_value.add_notification.side_effect = RuntimeError(
                "Notification service unavailable"
            )
            response = FollowRealmView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["changed"])
        self.assertEqual(
            self.get_profile(self.viewer).data["data"]["connectionStats"][
                "followerCount"
            ],
            1,
        )
        publish.assert_called_once()
        self.assertEqual(
            tuple(map(str, publish.call_args.args)),
            (
                str(self.viewer.entity_id),
                str(self.owner.entity_id),
                "follow_request_approved",
            ),
        )
