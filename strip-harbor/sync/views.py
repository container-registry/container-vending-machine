import logging

import stripe
from django.conf import settings
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import sync_subscription

log = logging.getLogger(__name__)

SUBSCRIPTION_EVENTS = {
    "customer.subscription.created",
    "customer.subscription.updated",
    "customer.subscription.deleted",
}
INVOICE_EVENTS = {
    "invoice.paid",
    "invoice.payment_failed",
}


def subscription_id(event_type, obj):
    if event_type in SUBSCRIPTION_EVENTS:
        return obj["id"]
    if event_type in INVOICE_EVENTS:
        # Webhook endpoints on API versions before 2025-03-31 send invoice.subscription.
        details = (obj.get("parent") or {}).get("subscription_details") or {}
        return details.get("subscription") or obj.get("subscription")
    return None


@csrf_exempt
@require_POST
def stripe_webhook(request):
    try:
        event = stripe.Webhook.construct_event(
            request.body,
            request.headers.get("Stripe-Signature"),
            settings.STRIPE_WEBHOOK_SECRET,
        )
    except (ValueError, stripe.SignatureVerificationError):
        log.warning("Rejected webhook with invalid payload or signature")
        return HttpResponse(status=400)

    sub_id = subscription_id(event.type, event.data.object.to_dict())
    if not sub_id:
        return HttpResponse(status=200)

    log.info("Event %s %s for subscription %s", event.id, event.type, sub_id)
    # An exception here returns 500 and Stripe retries the event with backoff.
    sync_subscription(sub_id)
    return HttpResponse(status=200)
