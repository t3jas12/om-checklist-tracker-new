from django.urls import path

from . import views

app_name = "reports"

urlpatterns = [
    path("mail/", views.mail_settings, name="mail-settings"),
    path("mail/preview/", views.preview_digest, name="preview-digest"),
    path("mail/preview-weekly/", views.preview_weekly_digest, name="preview-weekly-digest"),
    path("mail/preview-monthly/", views.preview_monthly_digest, name="preview-monthly-digest"),
    path("mail/recipients/<int:recipient_id>/edit/", views.edit_recipient, name="edit-recipient"),
    path("mail/recipients/<int:recipient_id>/toggle/", views.toggle_recipient, name="toggle-recipient"),
    path("mail/recipients/<int:recipient_id>/delete/", views.delete_recipient, name="delete-recipient"),
]
