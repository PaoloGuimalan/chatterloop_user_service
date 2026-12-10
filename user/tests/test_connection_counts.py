from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from entity.models import Connection, Entity
from user.models import Account
from user.views import BlockedUserList, UserAccountManagement, UserContacts


class ConnectionCountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alex = cls.make_account("alex")
        cls.sam = cls.make_account("sam")
        cls.kim = cls.make_account("kim")

    @staticmethod
    def make_account(name):
        return Account.objects.create(
            entity=Entity.objects.create(type="user"),
            username=f"counter_{name}",
            first_name=name,
            last_name="Test",
            email=f"{name}@example.com",
            is_verified=True,
        )

    def setUp(self):
        self.factory = APIRequestFactory()
        self.notifications = self.enterContext(patch("user.views.NotificationService"))
        self.notifications.return_value.update_reference_status.return_value = True
        self.enterContext(patch("user.views.link_follows_for_connection"))
        self.enterContext(patch("user.views.purge_between"))
        self.enterContext(patch("user.views.emailer.send_contact_accepted_email"))
        self.enterContext(patch("user.views.RedisPubSubClient.publish_json_on_commit"))
        self.enterContext(patch("user.views.publish_profile_relationship_update"))

    def create_pair(self, first, second, *, connection_id, accepted=False):
        Connection.objects.bulk_create(
            [
                Connection(
                    connection_id=connection_id,
                    action_by=source.entity,
                    involved_entity=target.entity,
                    status=accepted,
                    type="single",
                )
                for source, target in [(first, second), (second, first)]
            ]
        )

    def contact_request(self, method, actor, **headers):
        request = getattr(self.factory, method)(
            "/contacts/", {"connection_id": "main-pair"}, format="json", **headers
        )
        request.entity = actor.entity
        force_authenticate(request, actor)
        return UserContacts.as_view()(request)

    def assert_counts(self, alex, sam, kim=0):
        for account, count in ((self.alex, alex), (self.sam, sam), (self.kim, kim)):
            account.refresh_from_db()
            self.assertEqual(account.connection_count, count, account.username)

    def test_removing_pending_request_never_decrements_either_account(self):
        self.create_pair(self.alex, self.sam, connection_id="main-pair")

        self.assertEqual(
            self.contact_request("delete", self.alex, HTTP_ACTION="remove").status_code,
            200,
        )
        self.assert_counts(0, 0)

    def test_accepting_twice_counts_one_unique_counterpart(self):
        self.create_pair(self.alex, self.sam, connection_id="main-pair")

        self.assertEqual(self.contact_request("put", self.sam).status_code, 200)
        self.assertEqual(self.contact_request("put", self.sam).status_code, 200)
        self.assert_counts(1, 1)

    def test_page_counterpart_counts_toward_the_personal_account_total(self):
        page = Entity.objects.create(type="realm")
        Connection.objects.bulk_create(
            [
                Connection(
                    connection_id="main-pair",
                    action_by=source,
                    involved_entity=target,
                    type="single",
                    status=False,
                )
                for source, target in [
                    (self.alex.entity, page),
                    (page, self.alex.entity),
                ]
            ]
        )

        self.assertEqual(self.contact_request("put", self.alex).status_code, 200)
        self.assert_counts(1, 0)

    def test_missing_notification_keeps_accepted_row_and_count_in_sync(self):
        self.create_pair(self.alex, self.sam, connection_id="main-pair")
        self.notifications.return_value.update_reference_status.return_value = False

        with patch("user.views.publish_profile_relationship_update") as publish:
            response = self.contact_request("put", self.sam)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Connection.objects.filter(connection_id="main-pair", status=True).exists()
        )
        self.assert_counts(1, 1)
        publish.assert_called_once()
        self.assertEqual(
            tuple(map(str, publish.call_args.args)),
            (
                str(self.alex.entity_id),
                str(self.sam.entity_id),
                "contact_request_accepted",
            ),
        )

    def test_blocking_an_accepted_contact_updates_both_accounts(self):
        self.create_pair(self.alex, self.sam, connection_id="main-pair", accepted=True)
        self.create_pair(self.alex, self.kim, connection_id="other-pair", accepted=True)
        for account, count in [(self.alex, 2), (self.sam, 1), (self.kim, 1)]:
            Account.objects.filter(pk=account.pk).update(connection_count=count)
        request = self.factory.post(
            "/blocks/", {"entityID": self.sam.entity_id}, format="json"
        )
        request.entity = self.alex.entity
        force_authenticate(request, self.alex)

        self.assertEqual(BlockedUserList.as_view()(request).status_code, 201)
        self.assert_counts(1, 0, 1)

    def test_removing_a_contact_with_missing_notification_repairs_both_totals(self):
        self.create_pair(self.alex, self.sam, connection_id="main-pair", accepted=True)
        self.create_pair(
            self.alex, self.kim, connection_id="retained-pair", accepted=True
        )
        Account.objects.filter(pk__in=[self.alex.pk, self.sam.pk]).update(
            connection_count=20
        )
        Account.objects.filter(pk=self.kim.pk).update(connection_count=1)
        self.notifications.return_value.update_reference_status.return_value = False

        self.assertEqual(
            self.contact_request("delete", self.alex, HTTP_ACTION="remove").status_code,
            200,
        )
        self.assert_counts(1, 0, 1)

    def test_retiring_an_account_updates_its_contacts_even_when_acting_as_a_page(self):
        self.create_pair(self.alex, self.sam, connection_id="main-pair", accepted=True)
        Account.objects.filter(pk__in=[self.alex.pk, self.sam.pk]).update(
            connection_count=1
        )
        request = self.factory.delete("/account/")
        request.entity = Entity.objects.create(type="realm")
        force_authenticate(request, self.alex)

        with (
            patch("user.utils.account_deletion.Message"),
            patch("user.utils.account_deletion.Notification"),
            patch("user.utils.account_deletion.Session"),
            patch("newsfeed.services.media_release.publish_media_release"),
        ):
            response = UserAccountManagement.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assert_counts(0, 0)
        self.assertFalse(self.alex.is_active)

    def test_saving_profile_details_does_not_overwrite_a_newer_count(self):
        self.create_pair(self.alex, self.sam, connection_id="main-pair", accepted=True)
        Account.objects.filter(pk=self.alex.pk).update(connection_count=1)
        request = self.factory.put(
            "/account/", {"first_name": "Alexander"}, format="json"
        )
        request.entity = self.alex.entity
        force_authenticate(request, self.alex)

        self.assertEqual(UserAccountManagement.as_view()(request).status_code, 200)
        self.alex.refresh_from_db()
        self.assertEqual(self.alex.first_name, "Alexander")
        self.assertEqual(self.alex.connection_count, 1)

    def test_database_rejects_a_negative_total(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Account.objects.filter(pk=self.alex.pk).update(connection_count=-1)
