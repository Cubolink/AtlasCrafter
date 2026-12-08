from django.urls import path
from . import views

urlpatterns = [
    path("settings/extensions/", views.catalog, name="extension_catalog"),
    path("settings/extensions/create/", views.family_form, name="extension_create"),
    path("settings/extensions/<int:family_id>/edit/", views.family_form, name="extension_edit"),
    path("settings/extensions/<int:family_id>/delete/", views.delete_family, name="extension_delete"),
    path("settings/extensions/<int:family_id>/releases/create/", views.release_form, name="extension_release_create"),
    path("settings/extension-releases/<int:release_id>/toggle/", views.toggle_release, name="extension_release_toggle"),
    path("settings/extension-releases/<int:release_id>/delete/", views.delete_release, name="extension_release_delete"),
    path("atlases/<int:atlas_id>/extensions/", views.atlas_extensions, name="atlas_extensions"),
]

