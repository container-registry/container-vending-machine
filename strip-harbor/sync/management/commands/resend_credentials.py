from django.core.management.base import BaseCommand

from sync import harbor
from sync.models import Subscription


class Command(BaseCommand):
    help = "Rotate the robot secret of a subscription and email the new credentials."

    def add_arguments(self, parser):
        parser.add_argument("subscription_id", help="Stripe subscription id, e.g. sub_123")

    def handle(self, subscription_id, **options):
        record = Subscription.objects.get(stripe_id=subscription_id)
        if record.robot_id is None:
            self.stderr.write(f"{subscription_id} has no robot account yet")
            return
        record.send_credentials(harbor.client().refresh_secret(record.robot_id))
        self.stdout.write(f"credentials_sent={record.credentials_sent}")
