import hashlib
import hmac
import json
import time
from io import StringIO
from unittest import mock

import responses
import stripe
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings

from . import harbor
from .models import Subscription

API = "https://harbor.example.com/api/v2.0"
SECRET = "S3cretFromHarbor"
NOW = int(time.time())
PERIOD_END = NOW + 30 * 86400
PULL_ACCESS = [
    {"resource": "repository", "action": "pull"},
    {"resource": "repository", "action": "list"},
    {"resource": "artifact", "action": "read"},
    {"resource": "artifact", "action": "list"},
    {"resource": "tag", "action": "list"},
]


def stripe_subscription(status="active", period_end=PERIOD_END, product_metadata=None):
    return stripe.Subscription.construct_from(
        {
            "id": "sub_1AbC",
            "object": "subscription",
            "status": status,
            "customer": {"id": "cus_9", "object": "customer", "email": "buyer@example.com", "name": "Buyer"},
            "items": {
                "object": "list",
                "data": [
                    {
                        "id": "si_1",
                        "object": "subscription_item",
                        "current_period_end": period_end,
                        "price": {
                            "id": "price_1",
                            "object": "price",
                            "product": {"id": "prod_1", "object": "product", "metadata": product_metadata or {}},
                        },
                    }
                ],
            },
        },
        "sk_test_dummy",
    )


def harbor_robot(disable=False, duration=33, creation_time=None):
    return {
        "id": 7,
        "name": "robot$product+sub_1abc",
        "description": "Stripe subscription sub_1AbC, customer cus_9",
        "level": "project",
        "duration": duration,
        "disable": disable,
        "editable": True,
        "expires_at": NOW + duration * 86400,
        "creation_time": creation_time or time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(NOW)),
        "permissions": [{"kind": "project", "namespace": "product", "access": PULL_ACCESS}],
    }


def body(call):
    return json.loads(call.request.body)


@override_settings(HARBOR_GRACE_DAYS=3)
class WebhookTest(TestCase):
    def setUp(self):
        patcher = mock.patch("stripe.Subscription.retrieve")
        self.retrieve = patcher.start()
        self.addCleanup(patcher.stop)
        self.retrieve.return_value = stripe_subscription()

    def post_event(self, event_type, obj, secret="whsec_test"):
        payload = json.dumps({"id": "evt_1", "object": "event", "type": event_type, "data": {"object": obj}})
        timestamp = int(time.time())
        signature = hmac.new(secret.encode(), f"{timestamp}.{payload}".encode(), hashlib.sha256).hexdigest()
        return self.client.post(
            "/stripe/webhook",
            data=payload,
            content_type="application/json",
            headers={"Stripe-Signature": f"t={timestamp},v1={signature}"},
        )

    def existing_subscription(self, status="active", robot_id=7):
        self.retrieve.return_value = stripe_subscription(status="active")
        with responses.RequestsMock() as rsps:
            rsps.post(
                f"{API}/robots", json={"id": robot_id, "name": "robot$product+sub_1abc", "secret": SECRET}, status=201
            )
            self.post_event("customer.subscription.created", {"id": "sub_1AbC", "object": "subscription"})
        mail.outbox.clear()
        self.retrieve.return_value = stripe_subscription(status=status)

    @responses.activate(assert_all_requests_are_fired=True)
    def test_rejects_invalid_signature(self):
        response = self.post_event("customer.subscription.created", {"id": "sub_1AbC"}, secret="whsec_wrong")
        self.assertEqual(response.status_code, 400)
        self.retrieve.assert_not_called()

    def test_subscription_created_creates_pull_only_robot_and_emails_credentials(self):
        with responses.RequestsMock() as rsps, self.assertLogs("sync", "INFO") as logs:
            create = rsps.post(
                f"{API}/robots",
                json={"id": 7, "name": "robot$product+sub_1abc", "secret": SECRET, "expires_at": PERIOD_END},
                status=201,
            )
            response = self.post_event("customer.subscription.created", {"id": "sub_1AbC", "object": "subscription"})

        self.assertEqual(response.status_code, 200)
        self.retrieve.assert_called_once_with(
            "sub_1AbC", expand=["customer", "items.data.price.product"], api_key="sk_test_dummy"
        )
        self.assertEqual(create.call_count, 1)
        self.assertEqual(
            body(create.calls[0]),
            {
                "name": "sub_1abc",
                "description": "Stripe subscription sub_1AbC, customer cus_9",
                "level": "project",
                "duration": 33,
                "disable": False,
                "permissions": [{"kind": "project", "namespace": "product", "access": PULL_ACCESS}],
            },
        )
        self.assertEqual(create.calls[0].request.headers["Authorization"], "Basic dmVuZGluZzpwYXNzd29yZA==")

        record = Subscription.objects.get(stripe_id="sub_1AbC")
        self.assertEqual((record.robot_id, record.robot_name, record.status), (7, "robot$product+sub_1abc", "active"))
        self.assertTrue(record.credentials_sent)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["buyer@example.com"])
        self.assertIn("robot$product+sub_1abc", mail.outbox[0].body)
        self.assertIn(SECRET, mail.outbox[0].body)
        self.assertNotIn(SECRET, "\n".join(logs.output))

    def test_product_metadata_selects_harbor_project(self):
        self.retrieve.return_value = stripe_subscription(product_metadata={"harbor_project": "enterprise"})
        with responses.RequestsMock() as rsps:
            create = rsps.post(f"{API}/robots", json={"id": 8, "name": "robot$enterprise+sub_1abc", "secret": SECRET})
            self.post_event("customer.subscription.created", {"id": "sub_1AbC", "object": "subscription"})
        self.assertEqual(body(create.calls[0])["permissions"][0]["namespace"], "enterprise")

    def test_incomplete_subscription_gets_no_robot(self):
        self.retrieve.return_value = stripe_subscription(status="incomplete")
        with responses.RequestsMock():
            response = self.post_event("customer.subscription.created", {"id": "sub_1AbC", "object": "subscription"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(Subscription.objects.get(stripe_id="sub_1AbC").robot_id)
        self.assertEqual(mail.outbox, [])

    def test_invoice_paid_reenables_and_extends_robot(self):
        self.existing_subscription()
        next_period_end = PERIOD_END + 30 * 86400
        self.retrieve.return_value = stripe_subscription(period_end=next_period_end)
        with responses.RequestsMock() as rsps:
            rsps.get(f"{API}/robots/7", json=harbor_robot(disable=True))
            update = rsps.put(f"{API}/robots/7")
            response = self.post_event(
                "invoice.paid",
                {"id": "in_1", "object": "invoice", "parent": {"subscription_details": {"subscription": "sub_1AbC"}}},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            body(update.calls[0]),
            {
                "name": "robot$product+sub_1abc",
                "description": "Stripe subscription sub_1AbC, customer cus_9",
                "level": "project",
                "duration": 63,
                "disable": False,
                "permissions": [{"kind": "project", "namespace": "product", "access": PULL_ACCESS}],
            },
        )
        self.assertEqual(mail.outbox, [])

    def test_invoice_event_from_pre_2025_api_version(self):
        self.existing_subscription()
        with responses.RequestsMock() as rsps:
            rsps.get(f"{API}/robots/7", json=harbor_robot())
            update = rsps.put(f"{API}/robots/7")
            self.post_event("invoice.paid", {"id": "in_1", "object": "invoice", "subscription": "sub_1AbC"})
        self.assertEqual(update.call_count, 1)

    def test_subscription_deleted_disables_robot(self):
        self.existing_subscription(status="canceled")
        with responses.RequestsMock() as rsps:
            rsps.get(f"{API}/robots/7", json=harbor_robot(), headers={"Set-Cookie": "sid=abc; Path=/; HttpOnly"})
            update = rsps.put(f"{API}/robots/7")
            self.post_event("customer.subscription.deleted", {"id": "sub_1AbC", "object": "subscription"})
        # Harbor's CSRF check rejects writes that send its session cookie back.
        self.assertNotIn("Cookie", update.calls[0].request.headers)
        sent = body(update.calls[0])
        self.assertTrue(sent["disable"])
        self.assertEqual(sent["duration"], 33)
        self.assertEqual(sent["name"], "robot$product+sub_1abc")

    def test_payment_failed_disables_robot(self):
        self.existing_subscription(status="past_due")
        with responses.RequestsMock() as rsps:
            rsps.get(f"{API}/robots/7", json=harbor_robot())
            update = rsps.put(f"{API}/robots/7")
            self.post_event(
                "invoice.payment_failed",
                {"id": "in_2", "object": "invoice", "parent": {"subscription_details": {"subscription": "sub_1AbC"}}},
            )
        self.assertTrue(body(update.calls[0])["disable"])

    def test_already_disabled_robot_is_not_updated(self):
        self.existing_subscription(status="unpaid")
        with responses.RequestsMock() as rsps:
            rsps.get(f"{API}/robots/7", json=harbor_robot(disable=True))
            self.post_event("customer.subscription.updated", {"id": "sub_1AbC", "object": "subscription"})

    def test_unrelated_event_is_ignored(self):
        with responses.RequestsMock():
            response = self.post_event("charge.succeeded", {"id": "ch_1", "object": "charge"})
        self.assertEqual(response.status_code, 200)
        self.retrieve.assert_not_called()

    def test_harbor_error_returns_500_so_stripe_retries(self):
        self.client.raise_request_exception = False
        with responses.RequestsMock() as rsps:
            rsps.post(f"{API}/robots", json={"errors": [{"code": "CONFLICT"}]}, status=409)
            response = self.post_event("customer.subscription.created", {"id": "sub_1AbC", "object": "subscription"})
        self.assertEqual(response.status_code, 500)
        self.assertIsNone(Subscription.objects.get(stripe_id="sub_1AbC").robot_id)

    def test_email_failure_keeps_robot_and_does_not_log_secret(self):
        with (
            responses.RequestsMock() as rsps,
            mock.patch("sync.models.send_mail", side_effect=OSError("smtp down")),
            self.assertLogs("sync", "INFO") as logs,
        ):
            rsps.post(f"{API}/robots", json={"id": 7, "name": "robot$product+sub_1abc", "secret": SECRET})
            response = self.post_event("customer.subscription.created", {"id": "sub_1AbC", "object": "subscription"})
        self.assertEqual(response.status_code, 200)
        record = Subscription.objects.get(stripe_id="sub_1AbC")
        self.assertEqual(record.robot_id, 7)
        self.assertFalse(record.credentials_sent)
        self.assertIn("resend_credentials sub_1AbC", "\n".join(logs.output))
        self.assertNotIn(SECRET, "\n".join(logs.output))

    def test_resend_credentials_rotates_secret(self):
        self.existing_subscription()
        with responses.RequestsMock() as rsps:
            refresh = rsps.patch(f"{API}/robots/7", json={"secret": "N3wSecretValue"})
            call_command("resend_credentials", "sub_1AbC", stdout=StringIO())
        self.assertEqual(body(refresh.calls[0]), {})
        self.assertIn("N3wSecretValue", mail.outbox[0].body)


class DurationTest(TestCase):
    def test_rounds_up_and_adds_grace(self):
        self.assertEqual(harbor.duration_days(0, 30 * 86400, 3), 33)
        self.assertEqual(harbor.duration_days(0, 30 * 86400 + 1, 3), 34)

    def test_counts_from_robot_creation_not_from_now(self):
        created = harbor.created_ts({"creation_time": "2026-01-01T00:00:00.000Z"})
        paid_until = created + 365 * 86400
        self.assertEqual(harbor.duration_days(created, paid_until, 0), 365)

    def test_minimum_one_day(self):
        self.assertEqual(harbor.duration_days(100, 50, 0), 1)
