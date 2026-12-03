from django.urls import include, path
import config
from panel import views

webhook_route = config.webhook_path().lstrip("/") or "telegram/webhook"

urlpatterns = [
    path("healthz", views.healthz_view, name="healthz"),
    path(webhook_route, views.telegram_webhook_view, name="telegram_webhook"),
    path("", include("panel.urls")),
]