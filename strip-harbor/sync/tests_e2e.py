"""End-to-end test against a real Harbor. Stripe is still mocked.

    HARBOR_E2E=1 HARBOR_URL=http://localhost:8080 HARBOR_USERNAME=admin \
    HARBOR_PASSWORD=Harbor12345 python manage.py test sync.tests_e2e \
    --settings=strip_harbor_api.test_settings
"""

import hashlib
import json
import os
import re
import time
import unittest
import uuid
from unittest import mock

import requests
from django.conf import settings
from django.core import mail
from django.test import TestCase

from . import harbor
from .models import Subscription, sync_subscription
from .tests import stripe_subscription

MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"


def push_tiny_image(base, auth, repo):
    def upload(data):
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        start = requests.post(f"{base}/v2/{repo}/blobs/uploads/", auth=auth, timeout=30)
        start.raise_for_status()
        location = start.headers["Location"]
        if location.startswith("/"):
            location = base + location
        put = requests.put(
            location,
            params={"digest": digest},
            data=data,
            auth=auth,
            headers={"Content-Type": "application/octet-stream"},
            timeout=30,
        )
        put.raise_for_status()
        return {"digest": digest, "size": len(data)}

    config = upload(b'{"architecture":"amd64","os":"linux","rootfs":{"type":"layers","diff_ids":[]}}')
    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_TYPE,
        "config": {"mediaType": "application/vnd.oci.image.config.v1+json", **config},
        "layers": [],
    }
    requests.put(
        f"{base}/v2/{repo}/manifests/v1",
        data=json.dumps(manifest),
        auth=auth,
        headers={"Content-Type": MANIFEST_TYPE},
        timeout=30,
    ).raise_for_status()


def pull_manifest_status(base, username, password, repo):
    """The registry token flow a docker client runs before `docker pull`."""
    token = requests.get(
        f"{base}/service/token",
        params={"service": "harbor-registry", "scope": f"repository:{repo}:pull"},
        auth=(username, password),
        timeout=30,
    )
    if not token.ok:
        return token.status_code
    return requests.get(
        f"{base}/v2/{repo}/manifests/v1",
        headers={"Authorization": f"Bearer {token.json()['token']}", "Accept": MANIFEST_TYPE},
        timeout=30,
    ).status_code


@unittest.skipUnless(os.environ.get("HARBOR_E2E") == "1", "set HARBOR_E2E=1 to run against a real Harbor")
class HarborEndToEndTest(TestCase):
    def setUp(self):
        self.base = settings.HARBOR_URL.rstrip("/")
        self.admin = (settings.HARBOR_USERNAME, settings.HARBOR_PASSWORD)
        self.project = f"vending-e2e-{uuid.uuid4().hex[:8]}"
        self.repo = f"{self.project}/app"
        requests.post(
            f"{self.base}/api/v2.0/projects",
            auth=self.admin,
            timeout=30,
            json={"project_name": self.project, "metadata": {"public": "false"}},
        ).raise_for_status()
        self.addCleanup(self.delete_project)
        push_tiny_image(self.base, self.admin, self.repo)

        patcher = mock.patch("stripe.Subscription.retrieve")
        self.retrieve = patcher.start()
        self.addCleanup(patcher.stop)

    def delete_project(self):
        api = f"{self.base}/api/v2.0"
        for record in Subscription.objects.exclude(robot_id=None):
            requests.delete(f"{api}/robots/{record.robot_id}", auth=self.admin, timeout=30)
        requests.delete(f"{api}/projects/{self.project}/repositories/app", auth=self.admin, timeout=30)
        requests.delete(f"{api}/projects/{self.project}", auth=self.admin, timeout=30).raise_for_status()

    def sync(self, status, period_end):
        self.retrieve.return_value = stripe_subscription(
            status=status, period_end=period_end, product_metadata={"harbor_project": self.project}
        )
        return sync_subscription("sub_1AbC")

    def test_robot_lifecycle(self):
        period_end = int(time.time()) + 30 * 86400
        record = self.sync("active", period_end)

        username = record.robot_name
        password = re.search(r"Password: (\S+)", mail.outbox[0].body).group(1)
        self.assertEqual(username, f"robot${self.project}+sub_1abc")
        self.assertEqual(pull_manifest_status(self.base, username, password, self.repo), 200)

        client = harbor.client()
        robot = client.get_robot(record.robot_id)
        self.assertFalse(robot["disable"])
        self.assertEqual(robot["duration"], 30 + settings.HARBOR_GRACE_DAYS)
        self.assertEqual(robot["permissions"][0]["namespace"], self.project)

        self.sync("canceled", period_end)
        self.assertTrue(client.get_robot(record.robot_id)["disable"])
        self.assertIn(pull_manifest_status(self.base, username, password, self.repo), (401, 403))

        self.sync("active", period_end + 30 * 86400)
        robot = client.get_robot(record.robot_id)
        self.assertFalse(robot["disable"])
        self.assertEqual(robot["duration"], 60 + settings.HARBOR_GRACE_DAYS)
        self.assertGreater(robot["expires_at"], period_end + 30 * 86400)
        self.assertEqual(pull_manifest_status(self.base, username, password, self.repo), 200)

        self.assertIn(pull_manifest_status(self.base, username, password, "library/other"), (401, 403, 404))
        self.assertEqual(len(mail.outbox), 1)
