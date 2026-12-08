from django.contrib import admin

from .models import Customer, Subscription


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ("stripe_id", "email", "name")


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ("stripe_id", "customer", "status", "harbor_project", "robot_name", "credentials_sent")
