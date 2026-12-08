import logging
import time
from urllib.parse import urlparse

import stripe
from django.conf import settings
from django.core.mail import send_mail
from django.db import models

from . import harbor

log = logging.getLogger(__name__)

# Every other status (incomplete, past_due, unpaid, canceled, paused, ...)
# means the customer has not paid for the current period.
ACTIVE_STATUSES = {"active", "trialing"}


class Customer(models.Model):
    stripe_id = models.CharField(max_length=255, unique=True)
    email = models.EmailField(blank=True)
    name = models.CharField(max_length=255, blank=True)

    def __str__(self):
        return self.email or self.stripe_id


class Subscription(models.Model):
    """One Stripe subscription = one pull-only robot account in one Harbor project."""

    stripe_id = models.CharField(max_length=255, unique=True)
    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name="subscriptions")
    status = models.CharField(max_length=32)
    harbor_project = models.CharField(max_length=255)
    paid_until = models.BigIntegerField(null=True, help_text="Unix time the current billing period ends")
    robot_id = models.BigIntegerField(null=True, blank=True)
    robot_name = models.CharField(max_length=255, blank=True)
    credentials_sent = models.BooleanField(default=False)

    def __str__(self):
        return self.stripe_id

    @property
    def has_access(self):
        return self.status in ACTIVE_STATUSES

    def grant_access(self):
        client = harbor.client()
        if self.robot_id is None:
            robot = client.create_robot(
                project=self.harbor_project,
                name=self.stripe_id.lower(),
                description=f"Stripe subscription {self.stripe_id}, customer {self.customer.stripe_id}",
                duration_days=harbor.duration_days(time.time(), self.paid_until, settings.HARBOR_GRACE_DAYS),
            )
            self.robot_id = robot["id"]
            self.robot_name = robot["name"]
            self.save()
            log.info("Created robot %s (id %s) for %s", self.robot_name, self.robot_id, self.stripe_id)
            self.send_credentials(robot["secret"])
            return

        robot = client.get_robot(self.robot_id)
        duration = harbor.duration_days(harbor.created_ts(robot), self.paid_until, settings.HARBOR_GRACE_DAYS)
        client.update_robot(robot, disable=False, duration_days=duration)
        log.info("Enabled robot %s for %s, duration %s days", self.robot_name, self.stripe_id, duration)

    def revoke_access(self):
        if self.robot_id is None:
            return
        client = harbor.client()
        robot = client.get_robot(self.robot_id)
        if not robot["disable"]:
            client.update_robot(robot, disable=True)
            log.info("Disabled robot %s for %s (status %s)", self.robot_name, self.stripe_id, self.status)

    def send_credentials(self, secret):
        registry = urlparse(settings.HARBOR_URL).netloc
        body = (
            f"Hello {self.customer.name or self.customer.email},\n\n"
            f"thank you for your subscription. Use these credentials to pull from {registry}:\n\n"
            f"  Username: {self.robot_name}\n"
            f"  Password: {secret}\n\n"
            f"  docker login {registry} --username '{self.robot_name}'\n"
            f"  docker pull {registry}/{self.harbor_project}/<image>:<tag>\n\n"
            "Access stays active as long as the subscription is paid.\n"
        )
        try:
            send_mail("Your registry credentials", body, None, [self.customer.email])
        except Exception:
            # Without the email the secret is lost, so the operator has to rotate it.
            log.exception(
                "Could not email credentials for %s, run: manage.py resend_credentials %s",
                self.stripe_id,
                self.stripe_id,
            )
            return
        self.credentials_sent = True
        self.save(update_fields=["credentials_sent"])


def _harbor_project(subscription):
    product = subscription["items"]["data"][0]["price"]["product"]
    project = product.get("metadata", {}).get("harbor_project") or settings.HARBOR_DEFAULT_PROJECT
    if not project:
        raise ValueError(f"Product {product['id']} has no harbor_project metadata and HARBOR_DEFAULT_PROJECT is unset")
    return project


def sync_subscription(subscription_id):
    """Bring Harbor access in line with the current state of a Stripe subscription.

    The subscription is fetched from the API instead of taken from the event:
    events can arrive out of order, and their shape depends on the API version
    of the webhook endpoint.
    """
    sub = stripe.Subscription.retrieve(
        subscription_id,
        expand=["customer", "items.data.price.product"],
        api_key=settings.STRIPE_API_KEY,
    ).to_dict()

    stripe_customer = sub["customer"]
    customer, _ = Customer.objects.update_or_create(
        stripe_id=stripe_customer["id"],
        defaults={"email": stripe_customer.get("email") or "", "name": stripe_customer.get("name") or ""},
    )
    record, _ = Subscription.objects.get_or_create(
        stripe_id=sub["id"],
        defaults={"customer": customer, "harbor_project": _harbor_project(sub)},
    )
    record.status = sub["status"]
    # Since Stripe API version 2025-03-31 the billing period lives on the items.
    record.paid_until = max(item["current_period_end"] for item in sub["items"]["data"])
    record.save()

    if record.has_access:
        if record.robot_id is None and not customer.email:
            raise ValueError(f"Customer {customer.stripe_id} has no email, cannot deliver credentials")
        record.grant_access()
    else:
        record.revoke_access()
    return record
