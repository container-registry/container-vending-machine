# The Container Vending Machine

Sell software as container images: a customer subscribes in [Stripe](https://stripe.com/billing), gets pull-only credentials for a [Harbor](https://goharbor.io) project, and loses access when they stop paying.

Background: [Distributing Commercial Software Through Container Images](https://container-registry.com/posts/distributing-commercial-software-through-container-images/).

This is a small Django app that receives Stripe webhooks and manages Harbor robot accounts over the Harbor v2.0 API. It is an example to read and adapt, not a product.

## How it works

Every Stripe subscription gets one project-level robot account in Harbor with pull-only access to one project. The project is taken from the `harbor_project` metadata of the Stripe product, or from `HARBOR_DEFAULT_PROJECT`. One project per product means the subscription decides which images a customer can pull.

On each handled event the app fetches the subscription from the Stripe API and brings Harbor in line with it. It does not trust the event payload: events can arrive out of order, and their shape depends on the API version of the webhook endpoint.

| Stripe event | Subscription status | Harbor action |
|---|---|---|
| `customer.subscription.created` / `updated` | `active`, `trialing`, no robot yet | `POST /robots`, credentials are emailed once |
| `customer.subscription.updated`, `invoice.paid` | `active`, `trialing` | `PUT /robots/{id}`: `disable=false`, expiry extended to the new period end |
| `invoice.payment_failed`, `customer.subscription.updated` | `past_due`, `unpaid`, `paused`, `incomplete`, ... | `PUT /robots/{id}`: `disable=true` |
| `customer.subscription.deleted` | `canceled` | `PUT /robots/{id}`: `disable=true` |

A subscription that starts `incomplete` (payment not yet confirmed) gets its robot on the `customer.subscription.updated` event that makes it `active`.

### Why the robot expires with the billing period

The robot's expiry is set to the end of the paid period plus `HARBOR_GRACE_DAYS`, and moved forward on every renewal. Access is also disabled explicitly when a payment fails or the subscription ends.

A robot that never expires (`duration: -1`) would depend entirely on webhooks arriving. If the app is down or a webhook is lost, an unpaid customer keeps access indefinitely. With an expiry the failure mode is the other way round: access ends on its own, and Stripe's webhook retries or the next renewal restore it. The grace days cover the gap between the period end and the renewal invoice being paid.

Disabled robots are kept, not deleted, so a customer who pays again keeps the same credentials.

## Harbor API calls

Base path `/api/v2.0`, HTTP basic auth.

```text
POST /robots
{
  "name": "sub_1abc",                       # lowercased Stripe subscription id
  "description": "Stripe subscription sub_1AbC, customer cus_9",
  "level": "project",
  "duration": 33,                           # days from creation, see above
  "disable": false,
  "permissions": [{
    "kind": "project",
    "namespace": "<project name>",
    "access": [
      {"resource": "repository", "action": "pull"},
      {"resource": "repository", "action": "list"},
      {"resource": "artifact",   "action": "read"},
      {"resource": "artifact",   "action": "list"},
      {"resource": "tag",        "action": "list"}
    ]
  }]
}
-> 201 {"id": 7, "name": "robot$<project>+sub_1abc", "secret": "...", "expires_at": ...}

GET   /robots/{id}
PUT   /robots/{id}   the robot as returned by GET, with "disable" and "duration" changed
PATCH /robots/{id}   {} -> {"secret": "..."}   only used by resend_credentials
```

Things that are easy to get wrong:

- `PUT /robots/{id}` overwrites description, disable and permissions and rejects a changed `name` or `level`, so it needs the full robot, not just `{"disable": true}`.
- `duration` counts days from the robot's creation time, not from now.
- Harbor answers basic-auth API calls with a `sid` session cookie. A client that sends it back, like a `requests.Session` with default settings, has its writes rejected with `403 request carries neither Sec-Fetch-Site nor Origin`. The client in [`sync/harbor.py`](strip-harbor/sync/harbor.py) does not store cookies.
- The old `/projects/{id}/robots` endpoint and the `helm-chart-version` resource are gone from current Harbor.

## Code

- [`strip-harbor/sync/views.py`](strip-harbor/sync/views.py): webhook endpoint, signature verification, event routing.
- [`strip-harbor/sync/models.py`](strip-harbor/sync/models.py): `Customer` and `Subscription` records and the access logic (`sync_subscription`, `grant_access`, `revoke_access`).
- [`strip-harbor/sync/harbor.py`](strip-harbor/sync/harbor.py): Harbor API client.
- [`strip-harbor/sync/tests.py`](strip-harbor/sync/tests.py): tests with mocked Stripe and Harbor that assert the exact requests.
- [`strip-harbor/sync/tests_e2e.py`](strip-harbor/sync/tests_e2e.py): the same lifecycle against a real Harbor, including registry pulls with the robot credentials.

## Setup

### Harbor

1. Create one private project per product you sell and push your images there.
2. Create a Harbor user for this app and add it to each product project with the **Project Admin** role. Maintainer is not enough to create robot accounts. Avoid using the Harbor admin account.

### Stripe

1. Optional: set metadata `harbor_project=<project name>` on each product. Without it `HARBOR_DEFAULT_PROJECT` is used.
2. Add a webhook endpoint `https://<your host>/stripe/webhook` with the events `customer.subscription.created`, `customer.subscription.updated`, `customer.subscription.deleted`, `invoice.paid` and `invoice.payment_failed`.
3. Customers need an email address, the credentials are sent there.

### Environment variables

| Variable | Required | Description |
|---|---|---|
| `DJANGO_SECRET_KEY` | yes | Django secret key |
| `DJANGO_DEBUG` | no | `true` for local development |
| `DJANGO_ALLOWED_HOSTS` | no | Comma separated, default `localhost,127.0.0.1` |
| `DATABASE_PATH` | no | SQLite file, default `strip-harbor/db.sqlite3` |
| `STRIPE_API_KEY` | yes | Secret or restricted key that can read subscriptions, customers and products |
| `STRIPE_WEBHOOK_SECRET` | yes | `whsec_...` signing secret of the webhook endpoint |
| `HARBOR_URL` | yes | e.g. `https://harbor.example.com` |
| `HARBOR_USERNAME`, `HARBOR_PASSWORD` | yes | The Harbor user from above |
| `HARBOR_DEFAULT_PROJECT` | no | Project for products without `harbor_project` metadata |
| `HARBOR_GRACE_DAYS` | no | Days of access after the period end, default `3` |
| `EMAIL_BACKEND` | no | Default SMTP. `django.core.mail.backends.console.EmailBackend` prints mails to stdout for local testing |
| `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS` | no | SMTP settings of your mail provider |
| `DEFAULT_FROM_EMAIL` | no | Sender address |

### Run

Requires Python 3.12 or newer.

```shell
cd strip-harbor
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export DJANGO_SECRET_KEY=... STRIPE_API_KEY=sk_test_... STRIPE_WEBHOOK_SECRET=whsec_... \
  HARBOR_URL=https://harbor.example.com HARBOR_USERNAME=vending HARBOR_PASSWORD=... \
  HARBOR_DEFAULT_PROJECT=my-product \
  EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend
python manage.py migrate
python manage.py runserver 8000
```

For production, run `strip_harbor_api.wsgi:application` with a WSGI server such as gunicorn behind TLS, and use a database other than SQLite if you run more than one process.

## Testing with the Stripe CLI

```shell
stripe listen --forward-to localhost:8000/stripe/webhook
# prints "Your webhook signing secret is whsec_...": use it as STRIPE_WEBHOOK_SECRET

stripe trigger customer.subscription.created --override customer:email=buyer@example.com
# the console email backend prints the credentials; try them:
docker login harbor.example.com --username 'robot$my-product+sub_...'
docker pull harbor.example.com/my-product/<image>:<tag>

stripe subscriptions cancel sub_...
# the robot is disabled, docker pull now fails with unauthorized
```

`stripe trigger` creates a customer without an email unless you override it, and the app rejects such a subscription.

## Tests

```shell
pip install -r requirements-dev.txt
python manage.py test --settings=strip_harbor_api.test_settings
```

The end-to-end test needs a Harbor admin account because it creates and deletes a temporary project:

```shell
HARBOR_E2E=1 HARBOR_URL=http://localhost:8080 HARBOR_USERNAME=admin HARBOR_PASSWORD=Harbor12345 \
  python manage.py test sync.tests_e2e --settings=strip_harbor_api.test_settings
```

## Limitations

- Credentials are delivered once by email, in plain text. If sending fails the secret is lost; `python manage.py resend_credentials <sub_id>` rotates it and sends a new one. A customer portal that shows the secret once would be better.
- Only the first item of a subscription selects the Harbor project. One subscription with several products needs a system-level robot with several project permissions instead.
- Webhooks are processed synchronously. When Harbor or the mail server fails, the app returns 500 and relies on Stripe's retries. Two events for the same new subscription arriving at the same moment can race; one of them gets a `409` from Harbor and succeeds on retry.
- Access is revoked as soon as the status leaves `active`/`trialing`, including `past_due` while Stripe is still retrying the card. Add `past_due` to `ACTIVE_STATUSES` in `models.py` if you prefer to wait for the retries to end.
- A registry token issued before the robot was disabled stays valid until it expires (Harbor default `token_expiration`: 30 minutes). New logins fail immediately.
- There is no handling of refunds, plan changes between products, or customer email changes after the credentials were sent.

## Questions and issues

Open an issue on this repository.
