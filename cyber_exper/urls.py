from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import user_passes_test
from django.urls import path, reverse_lazy
from django.conf import settings
from django.conf.urls.static import static
from rest_framework_simplejwt.views import TokenRefreshView
from core import api, views
from core.admin import admin_site
from core.forms import (
    ProfileEmailPasswordResetForm,
    SecurityPasswordChangeForm,
    TailwindSetPasswordForm,
)
urlpatterns=[
 path("admin/",admin_site.urls), path("",views.dashboard,name="dashboard"),
 path("api/v1/token/",api.ProjectTokenObtainPairView.as_view(),name="api_token_obtain_pair"),
 path("api/v1/token/refresh/",TokenRefreshView.as_view(),name="api_token_refresh"),
 path("api/v1/records/",api.RecordsListAPIView.as_view(),name="api_records"),
 path("api/v1/records/<int:pk>/",api.RecordDetailAPIView.as_view(),name="api_record_detail"),
 path("api/v1/records/<int:pk>/recover/",api.RecordRecoveryAPIView.as_view(),name="api_record_recover"),
 path("api/v1/users/",api.DistrictUsersListAPIView.as_view(),name="api_district_users"),
 path("api/v1/users/<int:user_id>/records/",api.DistrictUserRecordsAPIView.as_view(),name="api_district_user_records"),
 path("dashboard/export/",views.export_dashboard_excel,name="export_dashboard_excel"),
 path("dashboard/map-district-records/",views.map_district_records,name="map_district_records"),
 path("login/",views.login_view,name="login"), path("logout/",views.logout_view,name="logout"),
 path("password-change/",user_passes_test(lambda user: user.is_superuser)(
     auth_views.PasswordChangeView.as_view(
         form_class=SecurityPasswordChangeForm,
         template_name="core/password_change_form.html",
         success_url=reverse_lazy("password_change_done"),
     )
 ),name="password_change"),
 path("password-change/done/",auth_views.PasswordChangeDoneView.as_view(
     template_name="core/password_change_done.html",
 ),name="password_change_done"),
 path("password-reset/",auth_views.PasswordResetView.as_view(
     form_class=ProfileEmailPasswordResetForm,
     template_name="core/password_reset_form.html",
     email_template_name="core/password_reset_email.html",
     subject_template_name="core/password_reset_subject.txt",
     success_url=reverse_lazy("password_reset_done"),
 ),name="password_reset"),
 path("password-reset/done/",auth_views.PasswordResetDoneView.as_view(
     template_name="core/password_reset_done.html",
 ),name="password_reset_done"),
 path("password-reset/<uidb64>/<token>/",views.SuperuserPasswordResetConfirmView.as_view(
     template_name="core/password_reset_confirm.html",
     form_class=TailwindSetPasswordForm,
     success_url=reverse_lazy("password_reset_complete"),
 ),name="password_reset_confirm"),
 path("password-reset/complete/",auth_views.PasswordResetCompleteView.as_view(
     template_name="core/password_reset_complete.html",
 ),name="password_reset_complete"),
 path("upload/",views.upload_excel,name="upload"), path("upload/<int:batch_id>/delete/",views.delete_upload,name="delete_upload"), path("records/",views.records,name="records"),
 path("records/delete-all/",views.delete_all_records,name="delete_all_records"),
 path("records/<int:pk>/delete/",views.delete_record,name="delete_record"),
 path("records/<int:pk>/",views.record_detail,name="record_detail"),
 path("records/<int:pk>/recover/",views.mark_record_recovered,name="mark_record_recovered"),
 path("assignments/",views.assignments,name="assignments"),
 path("assignment/<int:pk>/update/",views.update_assignment,name="update_assignment"),
 path("notifications/",views.notifications,name="notifications"),
 path("notifications/<int:pk>/read/",views.mark_notification_read,name="mark_notification_read"),
 path("pin-master/",views.pin_master,name="pin_master"),
 path("officers/",views.officers,name="officers"),
 path("reports/",views.reports,name="reports"),
 path("reports/export/recovered/",views.export_recovered_by_district_excel,name="export_recovered_by_district_excel"),
]
if settings.DEBUG: urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
