from django.contrib import admin
from django.urls import path

from sync import views

urlpatterns = [
    path("admin/", admin.site.urls),
    path("stripe/webhook", views.stripe_webhook),
]
