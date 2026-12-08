import os

for name, value in {
    "DJANGO_SECRET_KEY": "test",
    "STRIPE_API_KEY": "sk_test_dummy",
    "STRIPE_WEBHOOK_SECRET": "whsec_test",
    "HARBOR_URL": "https://harbor.example.com",
    "HARBOR_USERNAME": "vending",
    "HARBOR_PASSWORD": "password",
    "HARBOR_DEFAULT_PROJECT": "product",
}.items():
    os.environ.setdefault(name, value)

from .settings import *  # noqa: E402,F401,F403

EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
