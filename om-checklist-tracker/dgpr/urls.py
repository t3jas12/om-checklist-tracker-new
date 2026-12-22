from django.urls import path

from . import views

app_name = "dgpr"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("daily/save/", views.save_daily, name="save-daily"),
    path("lowest-remark/save/", views.save_lowest_inverter_remark, name="save-lowest-remark"),
    path("settings/save/", views.save_settings, name="save-settings"),
    path("settings/upload-projection/", views.upload_projection_sheet, name="upload-projection"),
    path("settings/delete-projections/", views.delete_projections, name="delete-projections"),
    path("setup/", views.setup_view, name="setup"),
    path("setup/inverter/add/", views.add_inverter, name="add-inverter"),
    path("setup/inverter/<int:inverter_id>/delete/", views.delete_inverter, name="delete-inverter"),
    path("import/", views.import_excel, name="import-excel"),
    path("export/xlsx/", views.export_xlsx, name="export-xlsx"),
    path("alerts/toggle/", views.toggle_alert_status, name="toggle-alert-status"),
    path("permissions/grant/", views.grant_permission, name="grant-permission"),
    path("permissions/<int:permission_id>/revoke/", views.revoke_permission, name="revoke-permission"),
]
