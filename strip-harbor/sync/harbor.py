"""Minimal Harbor v2.0 API client for project robot accounts.

Verified against the Harbor API spec (api/v2.0/swagger.yaml, /robots and
/robots/{robot_id}) and the robot handler (src/server/v2.0/handler/robot.go).
"""

import math
from datetime import datetime
from http.cookiejar import DefaultCookiePolicy

import requests
from django.conf import settings

# Pull-only access for a project robot. Resource and action names come from
# src/common/rbac/const.go (project scope policies).
PULL_ACCESS = [
    {"resource": "repository", "action": "pull"},
    {"resource": "repository", "action": "list"},
    {"resource": "artifact", "action": "read"},
    {"resource": "artifact", "action": "list"},
    {"resource": "tag", "action": "list"},
]

SECONDS_PER_DAY = 86400


class HarborError(Exception):
    def __init__(self, method, path, response):
        self.status_code = response.status_code
        super().__init__(f"{method} {path} returned {response.status_code}: {response.text[:300]}")


class Harbor:
    def __init__(self, url, username, password, timeout=30):
        self.api = url.rstrip("/") + "/api/v2.0"
        self.timeout = timeout
        self.session = requests.Session()
        self.session.auth = (username, password)
        self.session.headers["Accept"] = "application/json"
        # Harbor answers basic-auth API calls with a session cookie. A request
        # that sends it back is treated as a browser request and writes are
        # rejected by the CSRF check, so never store cookies.
        self.session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))

    def _request(self, method, path, **kwargs):
        response = self.session.request(method, self.api + path, timeout=self.timeout, **kwargs)
        if not response.ok:
            raise HarborError(method, path, response)
        return response

    def create_robot(self, project, name, description, duration_days):
        """Returns {"id", "name", "secret", "expires_at", ...}. The secret is only returned here."""
        body = {
            "name": name,
            "description": description,
            "level": "project",
            "duration": duration_days,
            "disable": False,
            "permissions": [{"kind": "project", "namespace": project, "access": PULL_ACCESS}],
        }
        return self._request("POST", "/robots", json=body).json()

    def get_robot(self, robot_id):
        return self._request("GET", f"/robots/{robot_id}").json()

    def update_robot(self, robot, disable, duration_days=None):
        """`robot` is the object returned by get_robot.

        PUT replaces description, disable and permissions and rejects a changed
        name or level, so the robot is sent back as Harbor returned it.
        """
        body = {
            "name": robot["name"],
            "description": robot.get("description", ""),
            "level": robot["level"],
            "duration": robot["duration"] if duration_days is None else duration_days,
            "disable": disable,
            "permissions": robot["permissions"],
        }
        self._request("PUT", f"/robots/{robot['id']}", json=body)

    def refresh_secret(self, robot_id):
        """An empty body makes Harbor generate and return a new secret."""
        return self._request("PATCH", f"/robots/{robot_id}", json={}).json()["secret"]


def client():
    return Harbor(settings.HARBOR_URL, settings.HARBOR_USERNAME, settings.HARBOR_PASSWORD)


def duration_days(start_ts, paid_until_ts, grace_days):
    """Harbor computes expires_at as robot creation time + duration days."""
    return max(1, math.ceil((paid_until_ts - start_ts) / SECONDS_PER_DAY) + grace_days)


def created_ts(robot):
    return datetime.fromisoformat(robot["creation_time"]).timestamp()
