from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from rest_framework.exceptions import PermissionDenied, ValidationError

from entity.models import Entity
from event.access import eligible_community_event_hosts, resolve_event_host
from event.announcements import set_announcement
from event.presentation import event_host


class CommunityHostTests(SimpleTestCase):
    def setUp(self):
        self.actor = Entity(pk="member", type="user")
        self.parent = SimpleNamespace(type="community", pk="realm", entity_id="community", entity=object())

    def test_both_modes_require_their_respective_permission(self):
        with (
            patch("event.access.actor_can_attend", return_value=True),
            patch("event.access.effective_realm_access", return_value=SimpleNamespace(allowed=True)),
            patch("event.access.eligible_community_event_hosts") as hosts,
        ):
            eligibility = hosts.return_value.filter.return_value
            eligibility.first.return_value = SimpleNamespace(host_as_community=True, host_as_self=True)
            self.assertIs(resolve_event_host(self.actor, self.parent), self.parent.entity)
            self.assertIs(resolve_event_host(self.actor, self.parent, "self"), self.actor)

            eligibility.first.return_value = SimpleNamespace(host_as_community=False, host_as_self=True)
            self.assertIs(resolve_event_host(self.actor, self.parent), self.actor)
            with self.assertRaises(PermissionDenied):
                resolve_event_host(self.actor, self.parent, "community")

            eligibility.first.return_value = SimpleNamespace(host_as_community=True, host_as_self=False)
            self.assertIs(resolve_event_host(self.actor, self.parent), self.parent.entity)
            with self.assertRaises(PermissionDenied):
                resolve_event_host(self.actor, self.parent, "self")

            eligibility.first.return_value = None
            with self.assertRaises(PermissionDenied):
                resolve_event_host(self.actor, self.parent)
            with self.assertRaises(ValidationError):
                resolve_event_host(self.actor, None, "self")

    def test_picker_uses_both_codes_with_realm_scoped_membership(self):
        queryset = eligible_community_event_hosts(self.actor)
        sql, params = queryset.query.sql_with_params()
        self.assertIn("host_as_self", sql)
        self.assertIn("realm.event.create", params)
        self.assertIn("realm.event.create.self", params)
        self.assertIn("member", params)

    def test_group_chat_uses_the_creators_active_identity_as_host(self):
        group = SimpleNamespace(type="group", parent_id=None, entity=object())
        with (
            patch("event.access.actor_can_attend", return_value=True),
            patch("event.access.effective_realm_access", return_value=SimpleNamespace(allowed=True)),
            patch("event.access.memberships") as members,
        ):
            group_membership = members.return_value.filter.return_value
            group_membership.exists.return_value = True
            self.assertIs(resolve_event_host(self.actor, group), self.actor)
            page = Entity(pk="member-page", type="realm")
            self.assertIs(resolve_event_host(page, group), page)
            with self.assertRaises(ValidationError):
                resolve_event_host(self.actor, group, "community")
            group_membership.exists.return_value = False
            with self.assertRaises(PermissionDenied):
                resolve_event_host(self.actor, group)

    def test_host_identity_preserves_the_person_or_page_under_the_community(self):
        account = SimpleNamespace(first_name="Maya", last_name="Santos", username="maya", profile=None, is_badged=True)
        parent = SimpleNamespace(pk="riders", entity_id="riders-entity", type="community", name="Weekend Riders", profile=None,
                                 is_verified=False)
        series = SimpleNamespace(realm=SimpleNamespace(parent=parent), title="Ride",
                                 host_entity=SimpleNamespace(type="user", users=account),
                                 host_entity_id="member")
        self.assertEqual(event_host(series)["name"], "Maya Santos")
        self.assertTrue(event_host(series)["is_verified"])
        page = SimpleNamespace(pk="page", entity_id="page-entity", type="page", name="Field Notes", profile=None, is_verified=True)
        series.host_entity = SimpleNamespace(type="realm", realms=page)
        series.host_entity_id = page.entity_id
        self.assertEqual(event_host(series)["realm_id"], "page")
        self.assertEqual(event_host(series)["name"], "Field Notes")
        series.host_entity_id = parent.entity_id
        self.assertEqual(event_host(series)["name"], "Weekend Riders")

    def test_personally_hosted_announcement_uses_normal_community_attribution(self):
        parent = SimpleNamespace(type="community", entity=object())
        series = SimpleNamespace(pk="event", realm=SimpleNamespace(parent=parent), host_entity=self.actor,
                                 access="public", announcement_audience=None, save=Mock())
        post = SimpleNamespace(pk="event-event", deleted_at=None, privacy_status="public")
        with (
            patch("event.announcements.Post.objects") as posts,
            patch("event.announcements.PostTag.objects") as tags,
            patch("event.announcements.enqueue_announcement") as enqueue,
        ):
            posts.get_or_create.return_value = post, True
            set_announcement(series)
        self.assertIs(posts.get_or_create.call_args.kwargs["defaults"]["entity"], self.actor)
        tags.get_or_create.assert_called_once_with(post=post, entity=parent.entity)
        enqueue.assert_called_once_with(series.pk)
