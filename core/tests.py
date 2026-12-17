from datetime import date, timedelta
from io import BytesIO
import tempfile
import time
from unittest.mock import patch

import pandas as pd
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.contrib.sessions.models import Session
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from openpyxl import load_workbook
from rest_framework.test import APIClient

from .admin import UserProfileAdminForm
from .forms import DistrictPinCodeUploadForm, RecoveryUpdateForm
from .importer import import_frame
from .models import (
    AccountLockout,
    Announcement,
    AuditLog,
    District,
    DistrictAssignment,
    ImportBatch,
    ImportError as ImportErrorRecord,
    MobileTheftRecord,
    Notification,
    PinCode,
    PoliceStation,
    RecoveryHistory,
    SecurityQuestionAnswer,
    UserProfile,
)


class ProjectTestCase(TestCase):
    def create_user(
        self,
        username,
        role,
        district=None,
        is_active_profile=True,
        police_station=None,
    ):
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create_user(username=username, password="test-pass-123")
        UserProfile.objects.create(
            user=user,
            role=role,
            full_name=username,
            district=district,
            police_station=police_station,
            is_active_profile=is_active_profile,
        )
        return user

    def create_record(self, request_id):
        return MobileTheftRecord.objects.create(request_id=request_id, imei="490154203237518")

    def create_assignment(self, record, officer, district=None):
        district = district or District.objects.create(
            district_name=f"District {record.request_id}",
            state_name="Test State",
        )
        return DistrictAssignment.objects.create(
            record=record,
            officer=officer,
            district=district,
            recovery_status_at_forwarding=record.recovery_status,
        )


class LoginPageTests(TestCase):
    def test_login_page_uses_design_and_shows_authentication_errors(self):
        response = self.client.get(reverse("login"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "min-h-screen lg:grid lg:grid-cols-2")
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, 'autocomplete="current-password"')
        self.assertContains(response, "/static/images/odisha-police-logo.webp")

        response = self.client.post(
            reverse("login"),
            {"username": "not-a-user", "password": "invalid-password"},
        )
        self.assertContains(response, "Invalid username or password.")

    def test_authenticated_session_expires_after_one_hour_of_inactivity(self):
        user = get_user_model().objects.create_user(
            username="session-user",
            password="test-pass-123",
        )
        UserProfile.objects.create(user=user, role="VIEWER", full_name="Session User")

        response = self.client.post(
            reverse("login"),
            {"username": user.username, "password": "test-pass-123"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            int(response.cookies[settings.SESSION_COOKIE_NAME]["max-age"]),
            60 * 60,
        )
        session_key = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        initial_expiry = Session.objects.get(session_key=session_key).expire_date

        time.sleep(0.02)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)
        refreshed_expiry = Session.objects.get(session_key=session_key).expire_date

        self.assertGreater(refreshed_expiry, initial_expiry)
        self.assertLessEqual(
            refreshed_expiry - timezone.now(),
            timedelta(hours=1),
        )

    def test_only_superusers_can_change_password_without_old_password(self):
        account = get_user_model().objects.create_superuser(
            username="password-change-superuser",
            email="password-change@example.test",
            password="test-pass-123",
        )
        self.client.force_login(account)

        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, reverse("password_change"))
        response = self.client.get(reverse("password_change"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Change password")
        self.assertContains(response, reverse("password_change"))
        self.assertNotContains(response, 'name="old_password"')
        self.assertContains(response, 'name="new_password1"')
        self.assertContains(response, 'name="new_password2"')
        self.assertContains(response, 'name="security_question"')
        self.assertContains(response, 'name="security_answer"')
        response = self.client.post(
            reverse("password_change"),
            {
                "security_question": "FIRST_SCHOOL",
                "security_answer": "Test School",
                "new_password1": "T8#vM2!qL9@xB4sW",
                "new_password2": "T8#vM2!qL9@xB4sW",
            },
        )

        self.assertRedirects(response, reverse("password_change_done"))
        account.refresh_from_db()
        self.assertTrue(account.check_password("T8#vM2!qL9@xB4sW"))
        security_answer = SecurityQuestionAnswer.objects.get(user=account)
        self.assertEqual(security_answer.question, "FIRST_SCHOOL")
        self.assertTrue(security_answer.answer_hash)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_security_answer_is_required_for_later_password_changes(self):
        account = get_user_model().objects.create_superuser(
            username="password-security-superuser",
            email="password-security@example.test",
            password="test-pass-123",
        )
        SecurityQuestionAnswer.objects.create(
            user=account,
            question="FIRST_PET",
            answer_hash="unused",
        )
        self.client.force_login(account)

        response = self.client.post(
            reverse("password_change"),
            {
                "security_question": "FIRST_PET",
                "security_answer": "Wrong answer",
                "new_password1": "T8#vM2!qL9@xB4sW",
                "new_password2": "T8#vM2!qL9@xB4sW",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The security answer is incorrect.")
        account.refresh_from_db()
        self.assertTrue(account.check_password("test-pass-123"))

    def test_district_user_does_not_see_or_access_password_change(self):
        account = get_user_model().objects.create_user(
            username="district-password-user",
            password="test-pass-123",
        )
        UserProfile.objects.create(
            user=account,
            role="DISTRICT",
            full_name="District Password User",
        )
        self.client.force_login(account)

        dashboard = self.client.get(reverse("dashboard"))
        self.assertNotContains(dashboard, reverse("password_change"))

        response = self.client.get(reverse("password_change"))

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(reverse("login")))


class DashboardAnnouncementTests(ProjectTestCase):
    def test_dashboard_shows_only_active_announcements_in_repeating_ticker(self):
        user = self.create_user("announcement-viewer", "VIEWER")
        active_announcement = Announcement.objects.create(
            title="Service update",
            message="The records service will be unavailable tonight.",
        )
        Announcement.objects.create(
            title="Expired notice",
            message="This notice should not appear.",
            is_active=False,
        )
        self.client.force_login(user)

        response = self.client.get(reverse("dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, active_announcement.title, count=2)
        self.assertContains(response, active_announcement.message, count=2)
        self.assertContains(response, "bg-gradient-to-r")
        self.assertContains(response, "announcement-track")
        self.assertNotContains(response, "Expired notice")
        self.assertNotContains(
            response,
            reverse("admin:core_announcement_changelist"),
        )

    def test_superuser_can_open_announcement_management_from_dashboard(self):
        superuser = get_user_model().objects.create_superuser(
            username="announcement-superuser",
            email="announcement-superuser@example.test",
            password="test-pass-123",
        )
        Announcement.objects.create(
            title="Admin notice",
            message="Manage this announcement.",
        )
        self.client.force_login(superuser)

        response = self.client.get(reverse("dashboard"))

        self.assertContains(
            response,
            reverse("admin:core_announcement_changelist"),
        )


class AuditLogNavigationTests(TestCase):
    def test_audit_logs_menu_is_only_shown_to_superusers(self):
        superuser = get_user_model().objects.create_superuser(
            username="audit-menu-superuser",
            email="audit-menu@example.test",
            password="test-pass-123",
        )
        self.client.force_login(superuser)

        response = self.client.get(reverse("dashboard"))

        audit_log_url = reverse("admin:core_auditlog_changelist")
        self.assertContains(response, audit_log_url)
        self.assertContains(response, ">Audit Logs</a>")

        district_user = get_user_model().objects.create_user(
            username="audit-menu-district",
            password="test-pass-123",
        )
        UserProfile.objects.create(
            user=district_user,
            role="DISTRICT",
            full_name="Audit Menu District",
        )
        self.client.force_login(district_user)

        response = self.client.get(reverse("dashboard"))
        self.assertNotContains(response, audit_log_url)
        self.assertNotContains(response, ">Audit Logs</a>")


class PasswordResetTests(TestCase):
    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="no-reply@example.test",
    )
    def test_only_superusers_can_reset_password_by_email(self):
        district_account = get_user_model().objects.create_user(
            username="district-reset-user",
            password="test-pass-123",
        )
        UserProfile.objects.create(
            user=district_account,
            role="DISTRICT",
            full_name="District Reset User",
            email="district-reset@example.test",
        )
        superuser = get_user_model().objects.create_superuser(
            username="reset-superuser",
            email="reset-superuser@example.test",
            password="test-pass-123",
        )
        self.assertContains(self.client.get(reverse("login")), "Forgot your password?")

        response = self.client.post(
            reverse("password_reset"),
            {"email": "district-reset@example.test"},
        )

        self.assertRedirects(response, reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 0)
        district_reset_url = reverse(
            "password_reset_confirm",
            kwargs={
                "uidb64": urlsafe_base64_encode(force_bytes(district_account.pk)),
                "token": default_token_generator.make_token(district_account),
            },
        )
        self.assertContains(
            self.client.get(district_reset_url),
            "Reset link is invalid or expired",
        )

        response = self.client.post(
            reverse("password_reset"),
            {"email": "reset-superuser@example.test"},
        )

        self.assertRedirects(response, reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["reset-superuser@example.test"])

        reset_url = reverse(
            "password_reset_confirm",
            kwargs={
                "uidb64": urlsafe_base64_encode(force_bytes(superuser.pk)),
                "token": default_token_generator.make_token(superuser),
            },
        )
        reset_page = self.client.get(reset_url, follow=True)
        self.assertContains(reset_page, "Choose a new password")
        response = self.client.post(
            reset_page.request["PATH_INFO"],
            {
                "new_password1": "R8$yQ2!mV7#pK4xN",
                "new_password2": "R8$yQ2!mV7#pK4xN",
            },
            follow=True,
        )

        self.assertContains(response, "Password reset complete")
        superuser.refresh_from_db()
        self.assertTrue(superuser.check_password("R8$yQ2!mV7#pK4xN"))
        self.assertFalse(superuser.check_password("test-pass-123"))


class RecordsAPITests(ProjectTestCase):
    def setUp(self):
        self.client = APIClient()
        self.district = District.objects.create(
            district_name="API North",
            state_name="Test State",
        )
        self.other_district = District.objects.create(
            district_name="API South",
            state_name="Test State",
        )
        self.officer = self.create_user(
            "api-north-officer",
            "DISTRICT",
            self.district,
        )
        self.other_officer = self.create_user(
            "api-south-officer",
            "DISTRICT",
            self.other_district,
        )
        self.record = MobileTheftRecord.objects.create(
            request_id="API-REQ-NORTH",
            imei="490154203237518",
            district=self.district,
        )
        self.other_record = MobileTheftRecord.objects.create(
            request_id="API-REQ-SOUTH",
            imei="490154203237526",
            district=self.other_district,
        )
        self.unmapped_record = MobileTheftRecord.objects.create(
            request_id="API-REQ-UNMAPPED",
            imei="490154203237534",
        )

    def authenticate(self, user):
        response = self.client.post(
            reverse("api_token_obtain_pair"),
            {"username": user.username, "password": "test-pass-123"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {response.data['access']}"
        )

    def test_jwt_authentication_and_record_search_respect_district_scope(self):
        response = self.client.get(reverse("api_records"))
        self.assertEqual(response.status_code, 401)

        self.authenticate(self.officer)
        response = self.client.get(
            reverse("api_records"),
            {"search": "API-REQ-NORTH", "district": "mapped"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], self.record.pk)
        self.assertEqual(response.data["results"][0]["district_name"], "API North")

        detail_response = self.client.get(
            reverse("api_record_detail", args=[self.other_record.pk])
        )
        self.assertEqual(detail_response.status_code, 404)

    def test_recovery_endpoint_updates_history_and_audit_log(self):
        self.authenticate(self.officer)

        response = self.client.post(
            reverse("api_record_recover", args=[self.record.pk]),
            {
                "recovery_date": "2026-12-10",
                "remarks": "Recovered through API",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.record.refresh_from_db()
        self.assertEqual(self.record.recovery_status, "RECOVERED")
        self.assertEqual(self.record.recovery_remarks, "Recovered through API")
        self.assertEqual(RecoveryHistory.objects.get(record=self.record).updated_by, self.officer)
        self.assertTrue(AuditLog.objects.filter(action="RECOVERY_STATUS_UPDATE").exists())

        repeated_response = self.client.post(
            reverse("api_record_recover", args=[self.record.pk]),
            {},
            format="json",
        )
        self.assertEqual(repeated_response.status_code, 409)

        forbidden_response = self.client.post(
            reverse("api_record_recover", args=[self.other_record.pk]),
            {},
            format="json",
        )
        self.assertEqual(forbidden_response.status_code, 404)

    def test_jwt_login_uses_existing_five_attempt_lockout(self):
        locked_user = self.create_user("api-locked-user", "VIEWER")

        for attempt in range(5):
            response = self.client.post(
                reverse("api_token_obtain_pair"),
                {"username": locked_user.username, "password": "wrong-password"},
                format="json",
            )
            self.assertEqual(response.status_code, 401)

        lockout = AccountLockout.objects.get(user=locked_user)
        self.assertTrue(lockout.is_locked)
        response = self.client.post(
            reverse("api_token_obtain_pair"),
            {"username": locked_user.username, "password": "test-pass-123"},
            format="json",
        )
        self.assertEqual(response.status_code, 401)

    def test_district_user_directory_is_superuser_only_and_minimal(self):
        self.authenticate(self.officer)
        forbidden_response = self.client.get(reverse("api_district_users"))
        self.assertEqual(forbidden_response.status_code, 403)

        superuser = get_user_model().objects.create_superuser(
            username="api-superuser",
            email="api-superuser@example.com",
            password="test-pass-123",
        )
        self.authenticate(superuser)
        response = self.client.get(reverse("api_district_users"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 2)
        listed_user = next(
            user for user in response.data["results"]
            if user["user_id"] == self.officer.pk
        )
        self.assertEqual(listed_user["district_id"], self.district.pk)
        self.assertNotIn("email", listed_user)
        self.assertNotIn("phone", listed_user)

    def test_district_user_records_endpoint_is_limited_to_the_target_district(self):
        superuser = get_user_model().objects.create_superuser(
            username="api-records-superuser",
            email="api-records-superuser@example.com",
            password="test-pass-123",
        )
        self.authenticate(superuser)
        response = self.client.get(
            reverse("api_district_user_records", args=[self.officer.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], self.record.pk)

        self.authenticate(self.officer)
        own_records_response = self.client.get(
            reverse("api_district_user_records", args=[self.officer.pk])
        )
        self.assertEqual(own_records_response.status_code, 200)
        self.assertEqual(own_records_response.data["count"], 1)

        other_user_response = self.client.get(
            reverse("api_district_user_records", args=[self.other_officer.pk])
        )
        self.assertEqual(other_user_response.status_code, 403)


class AccountLockoutTests(ProjectTestCase):
    def test_account_locks_after_five_failed_password_attempts(self):
        user = self.create_user("locked-user", "VIEWER")

        for attempt in range(4):
            response = self.client.post(
                reverse("login"),
                {"username": user.username, "password": "wrong-password"},
            )
            self.assertContains(response, "Invalid username or password.")
            self.assertFalse(AccountLockout.objects.filter(user=user, is_locked=True).exists())

        response = self.client.post(
            reverse("login"),
            {"username": user.username, "password": "wrong-password"},
        )
        self.assertContains(response, "locked after five failed sign-in attempts")
        lockout = AccountLockout.objects.get(user=user)
        self.assertEqual(lockout.failed_attempts, 5)
        self.assertTrue(lockout.is_locked)

        response = self.client.post(
            reverse("login"),
            {"username": user.username, "password": "test-pass-123"},
        )
        self.assertContains(response, "Contact a superadmin to unlock it.")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_only_superusers_can_unlock_accounts_from_admin(self):
        from django.contrib.auth import get_user_model

        locked_user = self.create_user("locked-account", "VIEWER")
        lockout = AccountLockout.objects.create(
            user=locked_user,
            failed_attempts=5,
            is_locked=True,
        )
        changelist_url = reverse("admin:core_accountlockout_changelist")

        application_admin = self.create_user("application-admin", "ADMIN")
        application_admin.is_staff = True
        application_admin.save(update_fields=["is_staff"])
        self.client.force_login(application_admin)
        self.assertEqual(self.client.get(changelist_url).status_code, 403)

        superuser = get_user_model().objects.create_superuser(
            username="lockout-superuser",
            email="lockout-superuser@example.test",
            password="test-pass-123",
        )
        self.client.force_login(superuser)
        response = self.client.post(
            changelist_url,
            {
                "action": "unlock_accounts",
                "_selected_action": str(lockout.pk),
                "index": "0",
            },
        )
        self.assertRedirects(response, changelist_url)
        lockout.refresh_from_db()
        self.assertFalse(lockout.is_locked)
        self.assertEqual(lockout.failed_attempts, 0)


class DistrictDeletionTests(ProjectTestCase):
    def test_deleting_district_cascades_lookup_and_assignment_rows_only(self):
        district = District.objects.create(
            district_name="Delete Me",
            state_name="Test State",
        )
        station = PoliceStation.objects.create(
            station_name="Central Station",
            district=district,
        )
        pin = PinCode.objects.create(
            pin_code="123456",
            post_office_name="Central",
            district=district,
        )
        officer = self.create_user(
            "district-delete-officer",
            "DISTRICT",
            district,
            police_station=station,
        )
        record = MobileTheftRecord.objects.create(
            request_id="REQ-DISTRICT-DELETE",
            district=district,
            police_station=station,
        )
        assignment = DistrictAssignment.objects.create(
            record=record,
            officer=officer,
            district=district,
            recovery_status_at_forwarding=record.recovery_status,
        )
        history = RecoveryHistory.objects.create(
            record=record,
            assignment=assignment,
            old_status="NOT_RECOVERED",
            new_status="UNDER_INVESTIGATION",
            updated_by=officer,
        )

        district.delete()

        self.assertFalse(PoliceStation.objects.filter(pk=station.pk).exists())
        self.assertFalse(PinCode.objects.filter(pk=pin.pk).exists())
        self.assertFalse(DistrictAssignment.objects.filter(pk=assignment.pk).exists())
        record.refresh_from_db()
        officer.profile.refresh_from_db()
        history.refresh_from_db()
        self.assertIsNone(record.district_id)
        self.assertIsNone(record.police_station_id)
        self.assertIsNone(officer.profile.district_id)
        self.assertIsNone(officer.profile.police_station_id)
        self.assertIsNone(history.assignment_id)


class UserProfileAdminFormTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        self.user = get_user_model().objects.create_user(
            username="profile-user",
            password="test-pass-123",
        )
        self.active_district = District.objects.create(
            district_name="Active District",
            state_name="Test State",
        )
        self.inactive_district = District.objects.create(
            district_name="Inactive District",
            state_name="Test State",
            is_active=False,
        )

    def test_district_is_optional_and_selectable(self):
        form = UserProfileAdminForm(
            data={
                "username": "viewer-account",
                "password": "b7$Pz!Aq9v#Lm2Rk",
                "role": "VIEWER",
                "full_name": "Test Viewer",
                "phone": "",
                "email": "viewer@example.com",
                "district": "",
                "is_active_profile": "on",
            }
        )

        self.assertTrue(form.fields["username"].required)
        self.assertTrue(form.fields["password"].required)
        self.assertFalse(form.fields["district"].required)
        self.assertNotIn("user", form.fields)
        self.assertNotIn("police_station", form.fields)
        self.assertFalse(form.fields["email"].required)
        self.assertEqual(form.fields["email"].label, "Email ID")
        self.assertEqual(form.fields["role"].label, "Category")
        self.assertEqual(form.fields["district"].label, "District")
        self.assertTrue(form.is_valid(), form.errors)
        profile = form.save()
        self.assertIsNone(profile.district)
        self.assertEqual(profile.email, "viewer@example.com")
        self.assertEqual(profile.user.username, "viewer-account")
        self.assertTrue(profile.user.check_password("b7$Pz!Aq9v#Lm2Rk"))

    def test_invalid_email_is_rejected(self):
        form = UserProfileAdminForm(
            data={
                "username": "invalid-email-user",
                "password": "b7$Pz!Aq9v#Lm2Rk",
                "role": "VIEWER",
                "full_name": "Test Viewer",
                "phone": "",
                "email": "not-an-email",
                "district": "",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("email", form.errors)

    def test_category_requires_its_matching_scope(self):
        district_form = UserProfileAdminForm(
            data={
                "username": "district-account",
                "password": "b7$Pz!Aq9v#Lm2Rk",
                "role": "DISTRICT",
                "full_name": "District User",
                "phone": "",
                "district": "",
                "is_active_profile": "on",
            }
        )
        self.assertFalse(district_form.is_valid())
        self.assertIn("district", district_form.errors)
        self.assertTrue(district_form.fields["district"].required)

        station_form = UserProfileAdminForm(
            data={
                "username": "station-account",
                "password": "b7$Pz!Aq9v#Lm2Rk",
                "role": "POLICE_STATION",
                "full_name": "Station User",
                "phone": "",
                "district": "",
            }
        )
        self.assertNotIn("police_station", station_form.fields)
        self.assertTrue(station_form.is_valid(), station_form.errors)
        profile = station_form.save()
        self.assertIsNone(profile.district)
        self.assertIsNone(profile.police_station)

    def test_admin_category_creates_staff_login(self):
        form = UserProfileAdminForm(
            data={
                "username": "new-admin-account",
                "password": "b7$Pz!Aq9v#Lm2Rk",
                "role": "ADMIN",
                "full_name": "New Admin",
                "phone": "",
                "district": "",
                "is_active_profile": "on",
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        profile = form.save()
        self.assertTrue(profile.user.is_staff)

    def test_admin_add_page_displays_optional_district_dropdown(self):
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        UserProfile.objects.create(user=self.user, role="ADMIN", full_name="Admin")
        self.client.force_login(self.user)

        response = self.client.get(reverse("admin:core_userprofile_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Category")
        self.assertContains(response, "Username")
        self.assertContains(response, "Password")
        self.assertNotContains(response, 'name="user"')
        self.assertNotContains(response, 'id="id_police_station"')
        self.assertContains(response, "Email ID")
        self.assertContains(response, "District")
        self.assertContains(response, "admin-autocomplete")
        self.assertEqual(self.client.get(reverse("admin:core_policestation_add")).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("admin:core_mobiletheftrecord_changelist")).status_code,
            200,
        )
        self.assertContains(response, "Dashboard")
        self.assertContains(response, 'href="/">Dashboard</a>')

    def test_only_superusers_can_change_existing_user_password_in_admin(self):
        target_user = get_user_model().objects.create_user(
            username="password-admin-target",
            password="initial-pass-123",
        )
        target_profile = UserProfile.objects.create(
            user=target_user,
            role="DISTRICT",
            full_name="Password Admin Target",
            district=self.active_district,
        )
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        UserProfile.objects.create(user=self.user, role="ADMIN", full_name="Admin")
        change_url = reverse(
            "admin:core_userprofile_change",
            args=[target_profile.pk],
        )
        self.client.force_login(self.user)

        response = self.client.get(change_url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="password"')
        response = self.client.post(
            change_url,
            {
                "username": target_user.username,
                "password": "Unallowed-change!82",
                "role": "DISTRICT",
                "full_name": "Password Admin Target",
                "phone": "",
                "email": "",
                "district": self.active_district.pk,
                "is_active_profile": "on",
                "_save": "Save",
            },
        )

        self.assertEqual(response.status_code, 302)
        target_user.refresh_from_db()
        self.assertTrue(target_user.check_password("initial-pass-123"))

        superuser = get_user_model().objects.create_superuser(
            username="password-admin-superuser",
            email="password-admin@example.test",
            password="initial-super-pass-123",
        )
        self.client.force_login(superuser)
        response = self.client.get(change_url)
        self.assertContains(response, 'name="password"')

        response = self.client.post(
            change_url,
            {
                "username": target_user.username,
                "password": "Allowed-change!82",
                "role": "DISTRICT",
                "full_name": "Password Admin Target",
                "phone": "",
                "email": "",
                "district": self.active_district.pk,
                "is_active_profile": "on",
                "_save": "Save",
            },
        )

        self.assertEqual(response.status_code, 302)
        target_user.refresh_from_db()
        self.assertTrue(target_user.check_password("Allowed-change!82"))

    def test_district_autocomplete_searches_by_district_name(self):
        searched_district = District.objects.create(
            district_name="Cedar Ridge",
            state_name="Test State",
        )
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        UserProfile.objects.create(user=self.user, role="ADMIN", full_name="Admin")
        self.client.force_login(self.user)

        response = self.client.get(
            reverse("admin:autocomplete"),
            {
                "app_label": "core",
                "model_name": "userprofile",
                "field_name": "district",
                "term": "Cedar",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["results"],
            [{"id": str(searched_district.pk), "text": str(searched_district)}],
        )


class DistrictPinCodeUploadTests(TestCase):
    def setUp(self):
        self.superuser = get_user_model().objects.create_superuser(
            username="pin-admin",
            email="admin@example.com",
            password="test-pass-123",
        )
        self.client.force_login(self.superuser)

    def make_excel_upload(self, rows, columns=("State", "District", "Pincode")):
        output = BytesIO()
        pd.DataFrame(rows, columns=columns).to_excel(output, index=False)
        return SimpleUploadedFile(
            "district-pins.xlsx",
            output.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_district_changelist_shows_excel_upload_action(self):
        response = self.client.get(reverse("admin:core_district_add"))
        self.assertContains(response, "Pin code")
        self.assertContains(response, "Upload PIN codes from Excel")

        response = self.client.get(reverse("admin:core_district_changelist"))
        self.assertContains(response, "Upload PIN codes from Excel")

    def test_district_edit_hides_unneeded_pin_fields(self):
        district = District.objects.create(
            district_name="Example District",
            state_name="Example State",
        )
        PinCode.objects.create(
            pin_code="123456",
            post_office_name="Example Post Office",
            district=district,
            verification_status="VERIFIED",
        )

        response = self.client.get(
            reverse("admin:core_district_change", args=[district.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "123456")
        self.assertNotContains(response, "Post office name")
        self.assertNotContains(response, "Verification status")

    def test_excel_upload_creates_district_and_pin_rows(self):
        response = self.client.post(
            reverse("admin:core_district_upload_pin_codes"),
            {
                "file": self.make_excel_upload(
                    [
                        ("Example State", "Example District", "012345"),
                        ("Example State", "Example District", "123456"),
                        ("Example State", "Example District", "123456"),
                        ("Example State", "Example District", "12345"),
                    ]
                )
            },
            follow=True,
        )

        self.assertEqual(response.redirect_chain[-1][0], reverse("admin:core_district_changelist"))
        self.assertContains(response, "Imported or updated 3 PIN code mapping(s): 2 added, 1 updated.")
        self.assertNotContains(response, "Confirmation Pending")
        district = District.objects.get(
            state_name="Example State",
            district_name="Example District",
        )
        pins = PinCode.objects.filter(district=district).order_by("pin_code")
        self.assertEqual(list(pins.values_list("pin_code", flat=True)), ["012345", "123456"])
        self.assertTrue(all(pin.verification_status == "VERIFIED" for pin in pins))
        self.assertTrue(all(pin.source == "Excel upload: district-pins.xlsx" for pin in pins))

    def test_upload_verifies_existing_mapping_and_keeps_other_district_mapping(self):
        district = District.objects.create(
            district_name="Example District",
            state_name="Example State",
        )
        other_district = District.objects.create(
            district_name="Other District",
            state_name="Other State",
        )
        existing_mapping = PinCode.objects.create(
            pin_code="754220",
            post_office_name="",
            district=district,
            source="Previous upload",
            verification_status="UNVERIFIED",
        )
        other_mapping = PinCode.objects.create(
            pin_code="754220",
            post_office_name="Other Office",
            district=other_district,
            source="Other upload",
            verification_status="UNVERIFIED",
        )

        response = self.client.post(
            reverse("admin:core_district_upload_pin_codes"),
            {
                "file": self.make_excel_upload(
                    [("Example State", "Example District", "754220")]
                )
            },
            follow=True,
        )

        self.assertContains(response, "0 added, 1 updated.")
        existing_mapping.refresh_from_db()
        other_mapping.refresh_from_db()
        self.assertEqual(existing_mapping.verification_status, "VERIFIED")
        self.assertEqual(existing_mapping.source, "Excel upload: district-pins.xlsx")
        self.assertEqual(other_mapping.district, other_district)
        self.assertEqual(other_mapping.verification_status, "UNVERIFIED")

    def test_upload_page_shows_sample_and_downloadable_workbook(self):
        response = self.client.get(reverse("admin:core_district_upload_pin_codes"))
        self.assertContains(response, "State")
        self.assertContains(response, "District")
        self.assertContains(response, "Pincode")
        self.assertContains(response, reverse("admin:core_district_pin_code_template"))

        response = self.client.get(reverse("admin:core_district_pin_code_template"))
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        self.assertEqual(
            list(workbook.active.values),
            [
                ("State", "District", "Pincode"),
                ("Example State", "Example District", "000000"),
            ],
        )

    def test_upload_is_restricted_to_superusers(self):
        user = get_user_model().objects.create_user(
            username="application-admin",
            password="test-pass-123",
            is_staff=True,
        )
        UserProfile.objects.create(user=user, role="ADMIN", full_name="Application Admin")
        self.client.force_login(user)

        response = self.client.get(reverse("admin:core_district_upload_pin_codes"))

        self.assertEqual(response.status_code, 403)

    def test_upload_form_rejects_csv(self):
        form = DistrictPinCodeUploadForm(
            files={
                "file": SimpleUploadedFile(
                    "district-pins.csv",
                    b"State,District,Pincode",
                    content_type="text/csv",
                )
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("file", form.errors)


class AuthorizationAndRecoveryTests(ProjectTestCase):
    def setUp(self):
        self.district = District.objects.create(district_name="North", state_name="Test State")
        self.other_district = District.objects.create(district_name="South", state_name="Test State")
        self.admin = self.create_user("admin", "ADMIN")
        self.officer = self.create_user("officer", "DISTRICT", self.district)
        self.other_officer = self.create_user("other", "DISTRICT", self.other_district)
        self.viewer = self.create_user("viewer", "VIEWER")
        self.record = self.create_record("REQ-001")
        self.other_record = self.create_record("REQ-002")
        self.record.district = self.district
        self.record.save(update_fields=["district"])
        self.other_record.district = self.other_district
        self.other_record.save(update_fields=["district"])
        self.assignment = self.create_assignment(self.record, self.officer, self.district)
        self.other_assignment = self.create_assignment(
            self.other_record, self.other_officer, self.other_district
        )

    def test_viewer_can_read_records_but_cannot_update_assignment(self):
        self.client.force_login(self.viewer)

        response = self.client.get(reverse("records"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.record.request_id)
        self.assertContains(response, self.other_record.request_id)

        response = self.client.post(
            reverse("update_assignment", args=[self.assignment.pk]),
            {"status": "RECOVERED"},
        )
        self.assertEqual(response.status_code, 403)
        self.record.refresh_from_db()
        self.assertEqual(self.record.recovery_status, "NOT_RECOVERED")
        self.assertEqual(self.client.post(reverse("upload")).status_code, 403)

    def test_district_category_sees_all_records_in_its_district(self):
        unassigned_district_record = self.create_record("REQ-UNASSIGNED")
        unassigned_district_record.district = self.district
        unassigned_district_record.save(update_fields=["district"])
        self.client.force_login(self.officer)

        response = self.client.get(reverse("records"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.record.request_id)
        self.assertContains(response, unassigned_district_record.request_id)
        self.assertNotContains(response, self.other_record.request_id)
        self.assertEqual(response.context["records"].paginator.count, 2)
        self.assertEqual(
            self.client.get(reverse("record_detail", args=[self.other_record.pk])).status_code,
            404,
        )
        dashboard_response = self.client.get(
            reverse("dashboard"),
            {"q": self.other_record.request_id},
        )
        self.assertEqual(dashboard_response.context["recent"].paginator.count, 0)

    def test_records_show_ten_per_page_and_keep_search_when_paginating(self):
        for index in range(19):
            self.create_record(f"REQ-PAGE-{index:02d}")
        self.client.force_login(self.admin)

        first_page = self.client.get(reverse("records"), {"q": "REQ", "page": "1"})
        page = first_page.context["records"]
        self.assertEqual(page.paginator.count, 21)
        self.assertEqual(len(page.object_list), 10)
        self.assertContains(first_page, "q=REQ&amp;page=2")

        third_page = self.client.get(reverse("records"), {"q": "REQ", "page": "3"})
        self.assertEqual(len(third_page.context["records"].object_list), 1)
        self.assertEqual(third_page.context["records"].number, 3)
        self.assertContains(third_page, "Record registry")
        self.assertContains(third_page, "bg-slate-950 px-3 text-sm font-bold")

    def test_records_table_hides_police_station_column(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse("records"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<th>Police station</th>", html=True)

    def test_record_delete_controls_are_admin_only(self):
        self.client.force_login(self.officer)
        officer_response = self.client.get(reverse("records"))
        self.assertNotContains(officer_response, "Delete all records")
        self.assertEqual(
            self.client.get(reverse("delete_record", args=[self.record.pk])).status_code,
            403,
        )
        self.assertEqual(self.client.get(reverse("delete_all_records")).status_code, 403)

        self.client.force_login(self.admin)
        admin_response = self.client.get(reverse("records"))
        self.assertContains(admin_response, "Delete all records")
        self.assertContains(admin_response, reverse("delete_record", args=[self.record.pk]))

    def test_individual_record_delete_requires_confirmation_and_cleans_related_rows(self):
        history = RecoveryHistory.objects.create(
            record=self.record,
            assignment=self.assignment,
            old_status="NOT_RECOVERED",
            new_status="RECOVERED",
            updated_by=self.officer,
        )
        self.client.force_login(self.admin)

        confirmation = self.client.get(reverse("delete_record", args=[self.record.pk]))
        self.assertEqual(confirmation.status_code, 200)
        self.assertTrue(MobileTheftRecord.objects.filter(pk=self.record.pk).exists())
        self.assertContains(confirmation, "This action cannot be undone.")

        response = self.client.post(reverse("delete_record", args=[self.record.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(MobileTheftRecord.objects.filter(pk=self.record.pk).exists())

        response = self.client.post(
            reverse("delete_record", args=[self.record.pk]),
            {"confirm": "yes"},
        )
        self.assertRedirects(response, reverse("records"))
        self.assertFalse(MobileTheftRecord.objects.filter(pk=self.record.pk).exists())
        self.assertFalse(DistrictAssignment.objects.filter(pk=self.assignment.pk).exists())
        self.assertFalse(RecoveryHistory.objects.filter(pk=history.pk).exists())
        self.assertTrue(AuditLog.objects.filter(action="DELETE_RECORD").exists())

    def test_delete_all_requires_phrase_and_audits_cascade(self):
        self.client.force_login(self.admin)

        confirmation = self.client.get(reverse("delete_all_records"))
        self.assertEqual(confirmation.status_code, 200)
        self.assertEqual(confirmation.context["record_count"], 2)
        self.assertContains(confirmation, "records in the database")

        invalid_response = self.client.post(
            reverse("delete_all_records"),
            {"confirmation": "DELETE"},
        )
        self.assertEqual(invalid_response.status_code, 200)
        self.assertEqual(MobileTheftRecord.objects.count(), 2)

        response = self.client.post(
            reverse("delete_all_records"),
            {"confirmation": "DELETE ALL"},
        )
        self.assertRedirects(response, reverse("records"))
        self.assertEqual(MobileTheftRecord.objects.count(), 0)
        self.assertEqual(DistrictAssignment.objects.count(), 0)
        self.assertTrue(
            AuditLog.objects.filter(
                action="DELETE_ALL_RECORDS",
                details__contains="Permanently deleted 2 records",
            ).exists()
        )

    def test_dashboard_search_matches_request_id_or_imei(self):
        self.other_record.imei = "123456789012345"
        self.other_record.save(update_fields=["imei"])
        self.client.force_login(self.admin)

        request_id_response = self.client.get(reverse("dashboard"), {"q": "REQ-002"})
        self.assertEqual(request_id_response.status_code, 200)
        self.assertEqual(request_id_response.context["recent"].paginator.count, 1)
        self.assertContains(request_id_response, self.other_record.request_id)

        imei_response = self.client.get(reverse("dashboard"), {"q": "123456789"})
        self.assertEqual(imei_response.context["recent"].paginator.count, 1)
        self.assertContains(imei_response, self.other_record.request_id)

    def test_dashboard_filters_by_district_and_hides_police_station_column(self):
        unmapped_record = self.create_record("REQ-UNMAPPED-FILTER")
        self.client.force_login(self.admin)

        district_response = self.client.get(
            reverse("dashboard"),
            {"district": str(self.district.pk)},
        )
        self.assertEqual(district_response.context["recent"].paginator.count, 1)
        self.assertContains(district_response, self.record.request_id)
        self.assertNotContains(district_response, self.other_record.request_id)
        self.assertNotContains(district_response, "Police station</th>")
        self.assertContains(
            district_response,
            f'data-district-value="{self.district.pk}"',
        )
        self.assertContains(district_response, 'role="combobox"')
        self.assertContains(district_response, 'name="district"')

        mapped_response = self.client.get(
            reverse("dashboard"),
            {"district": "mapped"},
        )
        self.assertEqual(mapped_response.context["recent"].paginator.count, 2)
        self.assertContains(mapped_response, self.record.request_id)
        self.assertContains(mapped_response, self.other_record.request_id)
        self.assertNotContains(mapped_response, unmapped_record.request_id)
        self.assertContains(mapped_response, 'data-district-value="mapped"')

        unmapped_response = self.client.get(
            reverse("dashboard"),
            {"district": "unmapped"},
        )
        self.assertEqual(unmapped_response.context["recent"].paginator.count, 1)
        self.assertContains(unmapped_response, unmapped_record.request_id)

        self.client.force_login(self.officer)
        officer_response = self.client.get(reverse("dashboard"))
        self.assertEqual(
            officer_response.context["district_options"],
            [(str(self.district.pk), f"{self.district.district_name}, {self.district.state_name}")],
        )
        self.assertNotContains(officer_response, f'value="{self.other_district.pk}"')

    def test_dashboard_excel_export_is_available_to_district_and_scoped(self):
        self.record.request_id = "=1+1"
        self.record.save(update_fields=["request_id"])
        self.client.force_login(self.officer)

        dashboard_response = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard_response, reverse("export_dashboard_excel"))

        response = self.client.get(reverse("export_dashboard_excel"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        self.assertIn("attachment;", response["Content-Disposition"])

        workbook = load_workbook(BytesIO(response.content), read_only=True)
        rows = list(workbook.active.values)
        self.assertEqual(rows[0][0], "Request ID")
        self.assertEqual([row[0] for row in rows[1:]], ["'=1+1"])

    def test_dashboard_excel_export_is_superuser_only_for_admin_role_and_respects_search(self):
        self.client.force_login(self.admin)
        dashboard_response = self.client.get(reverse("dashboard"))
        self.assertNotContains(dashboard_response, reverse("export_dashboard_excel"))
        self.assertEqual(self.client.get(reverse("export_dashboard_excel")).status_code, 403)

        from django.contrib.auth import get_user_model

        superuser = get_user_model().objects.create_superuser(
            username="root-exporter",
            email="root-exporter@example.test",
            password="test-pass-123",
        )
        self.client.force_login(superuser)

        dashboard_response = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard_response, reverse("export_dashboard_excel"))
        response = self.client.get(
            reverse("export_dashboard_excel"),
            {
                "q": self.other_record.request_id,
                "district": str(self.other_district.pk),
            },
        )
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        rows = list(workbook.active.values)
        self.assertEqual([row[0] for row in rows[1:]], [self.other_record.request_id])

    def test_dashboard_paginates_and_preserves_search_query(self):
        for index in range(20):
            record = self.create_record(f"REQ-PAGE-{index:02d}")
            record.district = self.district
            record.save(update_fields=["district"])
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse("dashboard"),
            {"q": "REQ", "district": str(self.district.pk), "page": "2"},
        )

        page = response.context["recent"]
        self.assertEqual(page.paginator.count, 21)
        self.assertEqual(page.number, 2)
        self.assertEqual(len(page.object_list), 1)
        self.assertContains(
            response,
            f"q=REQ&amp;district={self.district.pk}&amp;page=1",
        )
        self.assertContains(response, 'class="table !w-full align-middle"')
        self.assertContains(response, "bg-slate-950 px-3 text-sm font-bold")
        self.assertContains(response, 'aria-current="page"')

    def test_inactive_profile_cannot_access_application_pages(self):
        inactive = self.create_user("inactive", "VIEWER", is_active_profile=False)
        self.client.force_login(inactive)

        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 403)

    def test_staff_viewer_is_denied_django_admin(self):
        self.viewer.is_staff = True
        self.viewer.save(update_fields=["is_staff"])
        self.client.force_login(self.viewer)

        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response["Location"])

    def test_announcement_change_page_loads_tinymce(self):
        superuser = get_user_model().objects.create_superuser(
            username="announcement-superuser",
            email="announcement@example.test",
            password="test-pass-123",
        )
        announcement = Announcement.objects.create(
            title="Maintenance",
            message="The service will be unavailable tonight.",
        )
        self.client.force_login(superuser)

        response = self.client.get(
            reverse("admin:core_announcement_change", args=[announcement.pk])
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "tinymce.min.js")
        self.assertContains(response, "announcement-tinymce.js")
        self.assertContains(response, 'id="id_message"')

    def test_staff_admin_role_can_access_django_admin(self):
        self.admin.is_staff = True
        self.admin.save(update_fields=["is_staff"])
        self.client.force_login(self.admin)

        response = self.client.get(reverse("admin:index"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Audit logs")

    def test_recovery_update_validates_date_and_writes_history_and_audit(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("update_assignment", args=[self.assignment.pk]),
            {"status": "RECOVERED", "recovery_date": "not-a-date", "remarks": "Found"},
        )
        self.assertEqual(response.status_code, 302)
        self.record.refresh_from_db()
        self.assertEqual(self.record.recovery_status, "NOT_RECOVERED")
        self.assertFalse(RecoveryHistory.objects.exists())

        recovery_day = date(2026, 12, 9)
        response = self.client.post(
            reverse("update_assignment", args=[self.assignment.pk]),
            {"status": "RECOVERED", "recovery_date": recovery_day.isoformat(), "remarks": "Found"},
        )
        self.assertEqual(response.status_code, 302)
        self.record.refresh_from_db()
        self.assignment.refresh_from_db()
        self.assertEqual(self.record.recovery_status, "RECOVERED")
        self.assertEqual(self.record.recovery_date, recovery_day)
        self.assertEqual(self.assignment.acknowledgement_status, "ACKNOWLEDGED")
        self.assertEqual(RecoveryHistory.objects.get().new_status, "RECOVERED")
        self.assertEqual(AuditLog.objects.filter(action="RECOVERY_STATUS_UPDATE").count(), 1)

    def test_district_category_cannot_use_legacy_assignment_update(self):
        self.client.force_login(self.officer)

        response = self.client.post(
            reverse("update_assignment", args=[self.other_assignment.pk]),
            {"status": "RECOVERED"},
        )

        self.assertEqual(response.status_code, 403)

    def test_admin_cannot_update_archived_assignment(self):
        self.assignment.is_current = False
        self.assignment.save(update_fields=["is_current"])
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("update_assignment", args=[self.assignment.pk]),
            {"status": "RECOVERED"},
        )

        self.assertEqual(response.status_code, 404)

    def test_application_pages_render_for_admin(self):
        self.client.force_login(self.admin)
        detail_response = self.client.get(reverse("record_detail", args=[self.record.pk]))
        self.assertContains(detail_response, "User using this phone")
        self.assertContains(detail_response, "this person's connection to the phone is unverified")
        self.assertNotContains(detail_response, "Complainant")
        self.assertNotContains(detail_response, "<b>Police station</b>", html=True)

        paths = (
            reverse("dashboard"),
            reverse("upload"),
            reverse("records"),
            reverse("record_detail", args=[self.record.pk]),
            reverse("assignments"),
            reverse("notifications"),
            reverse("pin_master"),
            reverse("officers"),
            reverse("reports"),
        )

        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_officers_filters_and_paginates_accounts(self):
        self.client.force_login(self.admin)
        for index in range(12):
            self.create_user(
                f"filtered-{index}",
                "VIEWER",
                district=self.district,
                is_active_profile=index != 11,
            )

        response = self.client.get(
            reverse("officers"),
            {
                "q": "filtered",
                "role": "VIEWER",
                "district": str(self.district.pk),
                "status": "active",
                "page": "2",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["profiles"].paginator.count, 11)
        self.assertEqual(response.context["profiles"].number, 2)
        self.assertContains(response, "Officer directory")
        self.assertContains(response, "bg-slate-950 px-3 text-sm font-bold")

    def test_recovery_report_counts_and_exports_recovered_cases_by_district(self):
        unmapped_record = self.create_record("REQ-RECOVERED-UNMAPPED")
        for record, recovery_date in (
            (self.record, date(2026, 12, 1)),
            (self.other_record, date(2026, 12, 2)),
            (unmapped_record, date(2026, 12, 3)),
        ):
            record.recovery_status = "RECOVERED"
            record.recovery_date = recovery_date
            record.recovery_remarks = "Device recovered"
            record.save(
                update_fields=[
                    "recovery_status",
                    "recovery_date",
                    "recovery_remarks",
                ]
            )
        pending_record = self.create_record("REQ-NOT-RECOVERED")
        pending_record.district = self.district
        pending_record.save(update_fields=["district"])
        self.client.force_login(self.admin)

        report_response = self.client.get(reverse("reports"))

        self.assertEqual(report_response.context["total"], 4)
        self.assertEqual(report_response.context["total_recovered"], 3)
        self.assertEqual(report_response.context["recovered_district_count"], 2)
        recovered_by_district = {
            row["district__district_name"] or "Unmapped": row["recovered"]
            for row in report_response.context["bydistrict"]
        }
        self.assertEqual(
            recovered_by_district,
            {"North": 1, "South": 1, "Unmapped": 1},
        )
        export_url = reverse("export_recovered_by_district_excel")
        self.assertContains(report_response, export_url)

        export_response = self.client.get(export_url)

        self.assertEqual(export_response.status_code, 200)
        workbook = load_workbook(BytesIO(export_response.content), read_only=True)
        self.assertEqual(
            set(workbook.sheetnames),
            {"Summary", "North - Test State", "South - Test State", "Unmapped"},
        )
        summary_rows = list(workbook["Summary"].values)
        self.assertEqual(summary_rows[0], ("Total recovered mobiles", 3))
        self.assertEqual(summary_rows[1], ("Districts with recovered mobiles", 2))
        self.assertEqual(
            [row[0] for row in list(workbook["North - Test State"].values)[1:]],
            [self.record.request_id],
        )
        self.assertEqual(
            [row[0] for row in list(workbook["South - Test State"].values)[1:]],
            [self.other_record.request_id],
        )
        self.assertEqual(
            [row[0] for row in list(workbook["Unmapped"].values)[1:]],
            [unmapped_record.request_id],
        )
        self.assertNotIn(
            pending_record.request_id,
            [
                row[0]
                for sheet_name in workbook.sheetnames
                if sheet_name != "Summary"
                for row in list(workbook[sheet_name].values)[1:]
            ],
        )

    def test_recovery_report_filters_and_paginates_district_rows(self):
        self.client.force_login(self.admin)
        for index in range(11):
            district = District.objects.create(
                district_name=f"Report District {index:02d}",
                state_name="Report State",
            )
            record = self.create_record(f"REQ-REPORT-{index:02d}")
            record.district = district
            record.save(update_fields=["district"])

        page_response = self.client.get(reverse("reports"), {"page": "2"})
        self.assertEqual(page_response.context["bydistrict"].paginator.count, 13)
        self.assertEqual(page_response.context["bydistrict"].number, 2)
        self.assertEqual(len(page_response.context["bydistrict"].object_list), 3)

        state_response = self.client.get(
            reverse("reports"),
            {"state": "Report State"},
        )
        self.assertEqual(state_response.context["total"], 11)
        self.assertEqual(state_response.context["bydistrict"].paginator.count, 11)
        self.assertContains(state_response, "Report District 00")

        district = District.objects.get(district_name="Report District 04")
        district_response = self.client.get(
            reverse("reports"),
            {"district": str(district.pk)},
        )
        self.assertEqual(district_response.context["total"], 1)
        self.assertEqual(district_response.context["bydistrict"].paginator.count, 1)
        self.assertContains(district_response, "Report District 04")

        search_response = self.client.get(
            reverse("reports"),
            {"q": "Report District 07"},
        )
        self.assertEqual(search_response.context["total"], 1)
        self.assertContains(search_response, "Report District 07")

    def test_notification_read_action_is_limited_to_owner(self):
        other_viewer = self.create_user("other-viewer", "VIEWER")
        notification = Notification.objects.create(user=self.viewer, message="Assigned")
        self.client.force_login(other_viewer)

        response = self.client.post(
            reverse("mark_notification_read", args=[notification.pk]),
        )

        self.assertEqual(response.status_code, 404)
        notification.refresh_from_db()
        self.assertFalse(notification.is_read)

        self.client.force_login(self.viewer)
        response = self.client.post(
            reverse("mark_notification_read", args=[notification.pk]),
        )
        self.assertEqual(response.status_code, 302)
        notification.refresh_from_db()
        self.assertTrue(notification.is_read)

    def test_district_officer_can_view_and_read_notifications(self):
        notification = Notification.objects.create(
            user=self.officer,
            message="New records are available on your district dashboard.",
        )
        self.client.force_login(self.officer)

        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, reverse("notifications"))
        self.assertContains(dashboard, 'aria-label="1 unread notifications"')
        response = self.client.get(reverse("notifications"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, notification.message)

        response = self.client.post(
            reverse("mark_notification_read", args=[notification.pk]),
        )

        self.assertRedirects(response, reverse("notifications"))
        notification.refresh_from_db()
        self.assertTrue(notification.is_read)
        dashboard = self.client.get(reverse("dashboard"))
        self.assertNotContains(dashboard, 'class="nav-badge"')


class PoliceStationScopeTests(ProjectTestCase):
    def setUp(self):
        self.district = District.objects.create(district_name="North", state_name="Test State")
        self.station = PoliceStation.objects.create(
            station_name="Central",
            district=self.district,
        )
        self.other_station = PoliceStation.objects.create(
            station_name="East",
            district=self.district,
        )
        self.user = self.create_user(
            "station-user",
            "POLICE_STATION",
            district=self.district,
            police_station=self.station,
        )
        self.station_record = MobileTheftRecord.objects.create(
            request_id="REQ-CENTRAL",
            imei="490154203237518",
            district=self.district,
            police_station=self.station,
        )
        self.other_station_record = MobileTheftRecord.objects.create(
            request_id="REQ-EAST",
            imei="490154203237526",
            district=self.district,
            police_station=self.other_station,
        )

    def test_police_station_user_only_sees_its_station_records_and_case_pages(self):
        self.client.force_login(self.user)

        dashboard = self.client.get(reverse("dashboard"))
        self.assertEqual(dashboard.status_code, 200)
        self.assertContains(dashboard, self.station_record.request_id)
        self.assertNotContains(dashboard, self.other_station_record.request_id)
        records = self.client.get(reverse("records"))
        self.assertEqual(records.context["records"].paginator.count, 1)
        self.assertEqual(
            self.client.get(reverse("record_detail", args=[self.other_station_record.pk])).status_code,
            404,
        )
        self.assertEqual(self.client.get(reverse("assignments")).status_code, 403)
        self.assertEqual(self.client.get(reverse("notifications")).status_code, 403)
        self.assertEqual(self.client.get(reverse("reports")).status_code, 403)
        self.assertEqual(
            self.client.get(reverse("export_recovered_by_district_excel")).status_code,
            403,
        )

    def test_unassigned_police_station_user_does_not_get_broader_record_access(self):
        unassigned_user = self.create_user(
            "unassigned-station-user",
            "POLICE_STATION",
            district=self.district,
        )
        self.client.force_login(unassigned_user)

        dashboard = self.client.get(reverse("dashboard"))
        records = self.client.get(reverse("records"))

        self.assertEqual(dashboard.context["total"], 0)
        self.assertEqual(records.context["records"].paginator.count, 0)
        self.assertEqual(
            self.client.get(reverse("record_detail", args=[self.station_record.pk])).status_code,
            404,
        )

    def test_police_station_user_can_report_recovery_for_visible_record(self):
        self.client.force_login(self.user)
        detail_url = reverse("record_detail", args=[self.station_record.pk])
        response = self.client.get(detail_url)
        self.assertContains(response, "Mark as recovered")

        recovery_day = date(2026, 12, 9)
        response = self.client.post(
            reverse("mark_record_recovered", args=[self.station_record.pk]),
            {"recovery_date": recovery_day.isoformat(), "remarks": "Device handed over"},
        )

        self.assertRedirects(response, detail_url)
        self.station_record.refresh_from_db()
        self.assertEqual(self.station_record.recovery_status, "RECOVERED")
        self.assertEqual(self.station_record.recovery_date, recovery_day)
        self.assertEqual(self.station_record.recovery_remarks, "Device handed over")
        self.assertEqual(RecoveryHistory.objects.get().updated_by, self.user)
        self.assertEqual(AuditLog.objects.filter(action="RECOVERY_STATUS_UPDATE").count(), 1)


class DistrictRecordMappingTests(ProjectTestCase):
    def setUp(self):
        self.district = District.objects.create(
            district_name="North",
            state_name="Test State",
        )
        self.officer = self.create_user("north-officer", "DISTRICT", self.district)
        self.officer.profile.email = "north@example.test"
        self.officer.profile.save(update_fields=["email"])
        self.superuser = get_user_model().objects.create_superuser(
            username="mapping-superuser",
            email="superuser@example.test",
            password="test-pass-123",
        )
        PinCode.objects.create(
            pin_code="123456",
            district=self.district,
            verification_status="VERIFIED",
        )

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_HOST="smtp.test",
        EMAIL_HOST_USER="no-reply@example.test",
        EMAIL_HOST_PASSWORD="test-only",
        DEFAULT_FROM_EMAIL="no-reply@example.test",
    )
    def test_superuser_maps_eligible_records_and_notifies_district_officer(self):
        pin_only_record = MobileTheftRecord.objects.create(
            request_id="REQ-MAP-PIN",
            pin_code="123456",
        )
        district_record = MobileTheftRecord.objects.create(
            request_id="REQ-MAP-DISTRICT",
            district=self.district,
        )
        unverified_record = MobileTheftRecord.objects.create(
            request_id="REQ-MAP-UNVERIFIED",
            pin_code="654321",
        )
        PinCode.objects.create(
            pin_code="654321",
            district=self.district,
            verification_status="UNVERIFIED",
        )
        district_without_officer = District.objects.create(
            district_name="South",
            state_name="Test State",
        )
        no_officer_record = MobileTheftRecord.objects.create(
            request_id="REQ-MAP-NO-OFFICER",
            district=district_without_officer,
        )
        self.client.force_login(self.superuser)
        mail.outbox.clear()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("map_district_records"),
                follow=True,
            )

        self.assertContains(response, "Mapped 2 record(s)")
        self.assertContains(response, "Skipped 2 record(s)")
        pin_only_record.refresh_from_db()
        district_record.refresh_from_db()
        unverified_record.refresh_from_db()
        no_officer_record.refresh_from_db()
        self.assertEqual(pin_only_record.district, self.district)
        self.assertEqual(pin_only_record.state_name, self.district.state_name)
        self.assertEqual(district_record.district, self.district)
        self.assertIsNone(unverified_record.district)
        self.assertEqual(no_officer_record.district, district_without_officer)
        self.assertEqual(DistrictAssignment.objects.filter(officer=self.officer).count(), 2)

        notification = Notification.objects.get(user=self.officer)
        self.assertIn("2 existing record(s)", notification.message)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["north@example.test"])
        self.assertIn("North", mail.outbox[0].subject)
        self.assertEqual(response.context["pending_district_mapping_count"], 2)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("map_district_records"))
        self.assertEqual(DistrictAssignment.objects.filter(officer=self.officer).count(), 2)
        self.assertEqual(Notification.objects.filter(user=self.officer).count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_HOST="smtp.test",
        EMAIL_HOST_USER="no-reply@example.test",
        EMAIL_HOST_PASSWORD="test-only",
        DEFAULT_FROM_EMAIL="no-reply@example.test",
    )
    def test_newest_officer_gets_existing_records_without_assignment_transfer(self):
        existing_record = MobileTheftRecord.objects.create(
            request_id="REQ-MAP-EXISTING",
            district=self.district,
        )
        existing_assignment = self.create_assignment(
            existing_record,
            self.officer,
            self.district,
        )
        unassigned_record = MobileTheftRecord.objects.create(
            request_id="REQ-MAP-NEW",
            district=self.district,
        )
        newest_officer = self.create_user(
            "north-new-officer",
            "DISTRICT",
            self.district,
        )
        newest_officer.profile.email = "new-north@example.test"
        newest_officer.profile.save(update_fields=["email"])
        self.client.force_login(self.superuser)
        mail.outbox.clear()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("map_district_records"),
                follow=True,
            )

        self.assertContains(response, "Mapped 1 record(s)")
        self.assertContains(response, "Shared 1 existing record(s)")
        self.assertEqual(response.context["pending_district_mapping_count"], 0)
        dashboard_html = response.content.decode()
        map_form_start = dashboard_html.index(
            f'action="{reverse("map_district_records")}"'
        )
        map_form_end = dashboard_html.index("</form>", map_form_start)
        self.assertNotIn("disabled", dashboard_html[map_form_start:map_form_end])
        existing_assignment.refresh_from_db()
        self.assertEqual(existing_assignment.officer, self.officer)
        self.assertTrue(
            DistrictAssignment.objects.filter(
                record=unassigned_record,
                officer=newest_officer,
                is_current=True,
            ).exists()
        )
        newest_notifications = Notification.objects.filter(user=newest_officer)
        self.assertEqual(newest_notifications.count(), 2)
        self.assertTrue(
            newest_notifications.filter(
                message__contains="current assignments were not changed"
            ).exists()
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["new-north@example.test"])
        self.assertIn("their assignments were not changed", mail.outbox[0].body)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("map_district_records"))
        self.assertEqual(
            Notification.objects.filter(user=newest_officer).count(),
            2,
        )
        self.assertEqual(len(mail.outbox), 1)

    def test_only_superuser_can_map_district_records(self):
        record = MobileTheftRecord.objects.create(
            request_id="REQ-MAP-DENIED",
            pin_code="123456",
        )
        application_admin = self.create_user("mapping-admin", "ADMIN")
        self.client.force_login(application_admin)

        response = self.client.get(reverse("dashboard"))
        self.assertNotContains(response, reverse("map_district_records"))
        response = self.client.post(reverse("map_district_records"))

        self.assertEqual(response.status_code, 403)
        record.refresh_from_db()
        self.assertIsNone(record.district_id)
        self.assertFalse(DistrictAssignment.objects.exists())

    def test_ambiguous_verified_pin_maps_to_both_districts(self):
        competing_district = District.objects.create(
            district_name="South",
            state_name="Test State",
        )
        PinCode.objects.create(
            pin_code="123456",
            district=competing_district,
            verification_status="VERIFIED",
        )
        competing_officer = self.create_user(
            "south-officer",
            "DISTRICT",
            competing_district,
        )
        record = MobileTheftRecord.objects.create(
            request_id="REQ-MAP-AMBIGUOUS",
            pin_code="123456",
        )
        self.client.force_login(self.superuser)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("map_district_records"),
                follow=True,
            )

        record.refresh_from_db()
        self.assertContains(response, "Mapped 1 record(s)")
        self.assertIsNone(record.district)
        self.assertTrue(
            DistrictAssignment.objects.filter(
                record=record,
                officer=self.officer,
                district=self.district,
                is_current=True,
            ).exists()
        )
        self.assertTrue(
            DistrictAssignment.objects.filter(
                record=record,
                officer=competing_officer,
                district=competing_district,
                is_current=True,
            ).exists()
        )

        self.client.force_login(competing_officer)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, record.request_id)


class ImporterTests(ProjectTestCase):
    def setUp(self):
        self.district = District.objects.create(district_name="North", state_name="Test State")
        self.admin = self.create_user("admin", "ADMIN", self.district)
        self.officer = self.create_user("officer", "DISTRICT", self.district)
        self.batch = ImportBatch.objects.create(
            original_filename="records.csv",
            uploaded_by=self.admin,
        )

    def frame(self, **values):
        row = {
            "Request ID": "REQ-IMPORT",
            "IMEI": "490154203237518",
            "PIN Code": "",
            "Latest Access after lost": "",
        }
        row.update(values)
        return pd.DataFrame([row])

    def test_only_verified_pin_in_active_district_is_assigned(self):
        PinCode.objects.create(
            pin_code="123456",
            district=self.district,
            verification_status="UNVERIFIED",
        )
        imported = import_frame(self.frame(**{"PIN Code": "123456"}), self.batch, self.admin)

        record = MobileTheftRecord.objects.get()
        self.assertEqual(imported, 1)
        self.assertIsNone(record.district)
        self.assertFalse(DistrictAssignment.objects.exists())
        self.assertFalse(Notification.objects.exists())

        PinCode.objects.filter(pin_code="123456").update(verification_status="VERIFIED")
        self.batch.refresh_from_db()
        second_batch = ImportBatch.objects.create(
            original_filename="verified.csv",
            uploaded_by=self.admin,
        )
        import_frame(self.frame(**{"Request ID": "REQ-VERIFIED", "PIN Code": "123456"}), second_batch, self.admin)

        assigned_record = MobileTheftRecord.objects.get(request_id="REQ-VERIFIED")
        self.assertEqual(assigned_record.district, self.district)
        self.assertEqual(DistrictAssignment.objects.filter(record=assigned_record).count(), 1)
        notification = Notification.objects.get(user=self.officer)
        self.assertIn("1 new record(s)", notification.message)
        self.assertIn("North dashboard", notification.message)

    def test_batch_sends_one_summary_notification_to_assigned_district_officer(self):
        PinCode.objects.create(
            pin_code="123456",
            district=self.district,
            verification_status="VERIFIED",
        )
        frame = pd.DataFrame(
            [
                {"Request ID": "REQ-FIRST", "IMEI": "490154203237518", "PIN Code": "123456"},
                {"Request ID": "REQ-SECOND", "IMEI": "490154203237526", "PIN Code": "123456"},
            ]
        )

        imported = import_frame(frame, self.batch, self.admin)

        self.assertEqual(imported, 2)
        self.assertEqual(DistrictAssignment.objects.count(), 2)
        notifications = Notification.objects.filter(user=self.officer)
        self.assertEqual(notifications.count(), 1)
        self.assertIn("2 new record(s)", notifications.get().message)

    def test_import_routes_to_the_newest_active_district_officer(self):
        PinCode.objects.create(
            pin_code="123456",
            district=self.district,
            verification_status="VERIFIED",
        )
        newest_officer = self.create_user(
            "newest-district-officer",
            "DISTRICT",
            self.district,
        )

        import_frame(self.frame(**{"PIN Code": "123456"}), self.batch, self.admin)

        record = MobileTheftRecord.objects.get()
        self.assertTrue(
            DistrictAssignment.objects.filter(
                record=record,
                officer=newest_officer,
                is_current=True,
            ).exists()
        )
        self.assertTrue(Notification.objects.filter(user=newest_officer).exists())
        self.assertFalse(Notification.objects.filter(user=self.officer).exists())

    def test_import_routes_to_the_only_verified_mapping_when_other_mappings_conflict(self):
        competing_district = District.objects.create(
            district_name="Competing District",
            state_name="Test State",
        )
        PinCode.objects.create(
            pin_code="123456",
            district=self.district,
            verification_status="VERIFIED",
        )
        PinCode.objects.create(
            pin_code="123456",
            district=competing_district,
            verification_status="UNVERIFIED",
        )

        imported = import_frame(self.frame(**{"PIN Code": "123456"}), self.batch, self.admin)

        record = MobileTheftRecord.objects.get()
        self.assertEqual(imported, 1)
        self.assertEqual(record.district, self.district)
        self.assertTrue(DistrictAssignment.objects.filter(record=record, officer=self.officer).exists())
        self.assertTrue(Notification.objects.filter(user=self.officer).exists())

    def test_import_maps_ambiguous_verified_pin_to_both_districts(self):
        competing_district = District.objects.create(
            district_name="South",
            state_name="Test State",
        )
        PinCode.objects.create(
            pin_code="123456",
            district=self.district,
            verification_status="VERIFIED",
        )
        PinCode.objects.create(
            pin_code="123456",
            district=competing_district,
            verification_status="VERIFIED",
        )
        competing_officer = self.create_user(
            "south-officer",
            "DISTRICT",
            competing_district,
        )

        imported = import_frame(
            self.frame(
                **{
                    "PIN Code": "123456",
                }
            ),
            self.batch,
            self.admin,
        )

        record = MobileTheftRecord.objects.get()
        self.assertEqual(imported, 1)
        self.assertIsNone(record.district)
        self.assertTrue(
            DistrictAssignment.objects.filter(
                record=record,
                officer=self.officer,
                district=self.district,
            ).exists()
        )
        self.assertTrue(
            DistrictAssignment.objects.filter(
                record=record,
                officer=competing_officer,
                district=competing_district,
            ).exists()
        )

    def test_import_maps_ambiguous_verified_pin_without_address_match_to_both(self):
        competing_district = District.objects.create(
            district_name="South",
            state_name="Test State",
        )
        PinCode.objects.create(
            pin_code="123456",
            district=self.district,
            verification_status="VERIFIED",
        )
        PinCode.objects.create(
            pin_code="123456",
            district=competing_district,
            verification_status="VERIFIED",
        )
        competing_officer = self.create_user(
            "south-officer",
            "DISTRICT",
            competing_district,
        )

        imported = import_frame(
            self.frame(
                **{
                    "PIN Code": "123456",
                    "Address": "Main Road, Test State",
                }
            ),
            self.batch,
            self.admin,
        )

        record = MobileTheftRecord.objects.get()
        self.assertEqual(imported, 1)
        self.assertIsNone(record.district)
        self.assertEqual(DistrictAssignment.objects.filter(record=record).count(), 2)
        self.assertTrue(
            DistrictAssignment.objects.filter(
                record=record,
                officer=competing_officer,
                district=competing_district,
            ).exists()
        )

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        EMAIL_HOST="smtp.test",
        EMAIL_HOST_USER="no-reply@example.test",
        EMAIL_HOST_PASSWORD="test-only",
        DEFAULT_FROM_EMAIL="no-reply@example.test",
    )
    def test_batch_sends_email_and_keeps_in_app_notification(self):
        self.officer.profile.email = "district@example.test"
        self.officer.profile.save(update_fields=["email"])
        PinCode.objects.create(
            pin_code="123456",
            district=self.district,
            verification_status="VERIFIED",
        )
        mail.outbox.clear()

        with self.captureOnCommitCallbacks(execute=True):
            import_frame(self.frame(**{"PIN Code": "123456"}), self.batch, self.admin)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["district@example.test"])
        self.assertIn("North", mail.outbox[0].subject)
        self.assertTrue(Notification.objects.filter(user=self.officer).exists())

    def test_verified_pin_in_inactive_district_is_not_mapped(self):
        inactive_district = District.objects.create(
            district_name="Inactive",
            state_name="Test State",
            is_active=False,
        )
        PinCode.objects.create(
            pin_code="654321",
            district=inactive_district,
            verification_status="VERIFIED",
        )

        imported = import_frame(self.frame(**{"PIN Code": "654321"}), self.batch, self.admin)

        record = MobileTheftRecord.objects.get()
        self.assertEqual(imported, 1)
        self.assertIsNone(record.district)
        self.assertFalse(DistrictAssignment.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_inactive_officer_profile_does_not_receive_assignment(self):
        self.officer.profile.is_active_profile = False
        self.officer.profile.save(update_fields=["is_active_profile"])
        PinCode.objects.create(
            pin_code="123456",
            district=self.district,
            verification_status="VERIFIED",
        )

        import_frame(self.frame(**{"PIN Code": "123456"}), self.batch, self.admin)

        self.assertFalse(DistrictAssignment.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_import_maps_police_station_within_verified_district(self):
        PinCode.objects.create(
            pin_code="123456",
            district=self.district,
            verification_status="VERIFIED",
        )
        station = PoliceStation.objects.create(
            station_name="Central",
            district=self.district,
        )

        imported = import_frame(
            self.frame(**{"PIN Code": "123456", "Police Station": "central"}),
            self.batch,
            self.admin,
        )

        record = MobileTheftRecord.objects.get()
        self.assertEqual(imported, 1)
        self.assertEqual(record.police_station, station)

    def test_unknown_police_station_is_rejected(self):
        PinCode.objects.create(
            pin_code="123456",
            district=self.district,
            verification_status="VERIFIED",
        )

        imported = import_frame(
            self.frame(**{"PIN Code": "123456", "Police Station": "Unknown"}),
            self.batch,
            self.admin,
        )

        self.assertEqual(imported, 0)
        self.assertFalse(MobileTheftRecord.objects.exists())
        self.assertEqual(
            ImportErrorRecord.objects.get().reason,
            "Police station was not found in the mapped district",
        )

    def test_duplicate_request_id_and_imei_are_imported(self):
        frame = pd.DataFrame(
            [
                {"Request ID": "REQ-DUP", "IMEI": "490154203237518"},
                {"Request ID": "REQ-DUP", "IMEI": "490154203237518"},
            ]
        )

        imported = import_frame(frame, self.batch, self.admin)

        self.assertEqual(imported, 2)
        self.assertEqual(MobileTheftRecord.objects.filter(request_id="REQ-DUP").count(), 2)
        self.assertEqual(
            MobileTheftRecord.objects.filter(imei="490154203237518").count(),
            2,
        )
        self.assertFalse(ImportErrorRecord.objects.exists())

    def test_invalid_pin_is_rejected_without_truncating(self):
        imported = import_frame(self.frame(**{"PIN Code": "1234567"}), self.batch, self.admin)

        self.assertEqual(imported, 0)
        self.assertFalse(MobileTheftRecord.objects.exists())
        error = ImportErrorRecord.objects.get()
        self.assertEqual(error.reason, "PIN code must contain exactly six digits")

    def test_invalid_date_is_rejected_and_naive_timestamp_becomes_aware(self):
        invalid_batch = ImportBatch.objects.create(
            original_filename="invalid.csv",
            uploaded_by=self.admin,
        )
        imported = import_frame(
            self.frame(**{"Latest Access after lost": "not-a-date"}),
            invalid_batch,
            self.admin,
        )
        self.assertEqual(imported, 0)
        self.assertFalse(MobileTheftRecord.objects.exists())
        self.assertIn("valid date and time", ImportErrorRecord.objects.get().reason)

        valid_batch = ImportBatch.objects.create(
            original_filename="valid.csv",
            uploaded_by=self.admin,
        )
        import_frame(
            self.frame(**{"Request ID": "REQ-DATE", "Latest Access after lost": "2026-12-01 10:15:00"}),
            valid_batch,
            self.admin,
        )
        timestamp = MobileTheftRecord.objects.get().latest_access_after_lost
        self.assertTrue(timezone.is_aware(timestamp))

    def test_import_batch_rolls_back_on_unexpected_database_error(self):
        create_record = MobileTheftRecord.objects.create
        create_count = 0

        def create_then_fail(**kwargs):
            nonlocal create_count
            create_count += 1
            if create_count == 2:
                raise RuntimeError("database failure")
            return create_record(**kwargs)

        frame = pd.DataFrame(
            [
                {"Request ID": "REQ-FIRST", "IMEI": "490154203237518"},
                {"Request ID": "REQ-SECOND", "IMEI": "490154203237526"},
            ]
        )
        with patch(
            "core.importer.MobileTheftRecord.objects.create",
            side_effect=create_then_fail,
        ):
            with self.assertRaises(RuntimeError):
                import_frame(frame, self.batch, self.admin)

        self.assertFalse(MobileTheftRecord.objects.exists())
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.total_rows, 0)
        self.assertEqual(self.batch.imported_rows, 0)

    def test_recovery_form_rejects_invalid_date(self):
        form = RecoveryUpdateForm(
            {"status": "RECOVERED", "recovery_date": "2026-99-99", "remarks": "Found"}
        )

        self.assertFalse(form.is_valid())


class UploadIdempotencyTests(ProjectTestCase):
    def setUp(self):
        self.media_directory = tempfile.TemporaryDirectory()
        self.settings_override = override_settings(MEDIA_ROOT=self.media_directory.name)
        self.settings_override.enable()
        self.addCleanup(self.media_directory.cleanup)
        self.addCleanup(self.settings_override.disable)
        self.admin = self.create_user("upload-admin", "ADMIN")
        self.client.force_login(self.admin)

    def make_workbook(self, row):
        workbook = BytesIO()
        pd.DataFrame([row]).to_excel(workbook, index=False)
        return workbook.getvalue()

    def upload(self, workbook_content):
        return SimpleUploadedFile(
            "records.xlsx",
            workbook_content,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_same_spreadsheet_data_is_not_imported_twice(self):
        workbook_content = self.make_workbook(
            {"Request ID": "REQ-DUP", "IMEI": "490154203237518"}
        )

        first_response = self.client.post(
            reverse("upload"),
            {"file": self.upload(workbook_content)},
        )
        second_response = self.client.post(
            reverse("upload"),
            {"file": self.upload(workbook_content)},
        )

        self.assertRedirects(first_response, reverse("upload"))
        self.assertRedirects(second_response, reverse("upload"))
        self.assertEqual(MobileTheftRecord.objects.filter(request_id="REQ-DUP").count(), 1)
        self.assertEqual(ImportBatch.objects.count(), 1)

    def test_completed_excel_upload_notifies_the_matching_district_officer(self):
        district = District.objects.create(
            district_name="South District",
            state_name="Test State",
        )
        officer = self.create_user("south-officer", "DISTRICT", district)
        PinCode.objects.create(
            pin_code="123456",
            district=district,
            verification_status="VERIFIED",
        )
        workbook_content = self.make_workbook(
            {"Request ID": "REQ-NOTIFY", "IMEI": "490154203237518", "PIN Code": "123456"}
        )

        response = self.client.post(
            reverse("upload"),
            {"file": self.upload(workbook_content)},
            follow=True,
        )

        self.assertContains(response, "Import complete")
        record = MobileTheftRecord.objects.get(request_id="REQ-NOTIFY")
        self.assertEqual(record.district, district)
        notification = Notification.objects.get(user=officer)
        self.assertIn("1 new record(s)", notification.message)
        self.assertIn("South District", notification.message)

    def test_delete_upload_removes_file_and_batch_but_keeps_imported_records(self):
        workbook_content = self.make_workbook(
            {"Request ID": "REQ-DELETE-UPLOAD", "IMEI": "490154203237518"}
        )
        self.client.post(
            reverse("upload"),
            {"file": self.upload(workbook_content)},
        )
        batch = ImportBatch.objects.get()
        batch_id = batch.pk
        storage = batch.file.storage
        stored_file_name = batch.file.name
        self.assertTrue(storage.exists(stored_file_name))

        upload_page = self.client.get(reverse("upload"))
        self.assertContains(
            upload_page,
            reverse("delete_upload", args=[batch_id]),
        )

        response = self.client.post(
            reverse("delete_upload", args=[batch_id]),
            follow=True,
        )

        self.assertContains(response, "Upload records.xlsx was deleted.")
        self.assertFalse(ImportBatch.objects.filter(pk=batch_id).exists())
        self.assertFalse(storage.exists(stored_file_name))
        record = MobileTheftRecord.objects.get(request_id="REQ-DELETE-UPLOAD")
        self.assertIsNone(record.import_batch)
        self.assertTrue(AuditLog.objects.filter(action="DELETE_UPLOAD").exists())

        reupload_response = self.client.post(
            reverse("upload"),
            {"file": self.upload(workbook_content)},
            follow=True,
        )

        self.assertContains(reupload_response, "Import complete")
        self.assertEqual(MobileTheftRecord.objects.filter(request_id="REQ-DELETE-UPLOAD").count(), 2)

    def test_delete_all_records_clears_upload_file_and_allows_reupload(self):
        workbook_content = self.make_workbook(
            {"Request ID": "REQ-RESET", "IMEI": "490154203237518"}
        )
        self.client.post(
            reverse("upload"),
            {"file": self.upload(workbook_content)},
        )
        batch = ImportBatch.objects.get()
        storage = batch.file.storage
        stored_file_name = batch.file.name
        self.assertTrue(storage.exists(stored_file_name))

        confirmation = self.client.get(reverse("delete_all_records"))
        self.assertEqual(confirmation.context["batch_count"], 1)
        self.assertContains(confirmation, "stored spreadsheet files")

        delete_response = self.client.post(
            reverse("delete_all_records"),
            {"confirmation": "DELETE ALL"},
        )

        self.assertRedirects(delete_response, reverse("records"))
        self.assertEqual(MobileTheftRecord.objects.count(), 0)
        self.assertEqual(ImportBatch.objects.count(), 0)
        self.assertFalse(storage.exists(stored_file_name))

        reupload_response = self.client.post(
            reverse("upload"),
            {"file": self.upload(workbook_content)},
            follow=True,
        )

        self.assertContains(reupload_response, "Import complete")
        self.assertEqual(MobileTheftRecord.objects.filter(request_id="REQ-RESET").count(), 1)
        self.assertEqual(ImportBatch.objects.count(), 1)

    def test_legacy_batch_file_is_fingerprinted_before_duplicate_check(self):
        workbook_content = self.make_workbook(
            {"Request ID": "REQ-LEGACY", "IMEI": "490154203237518"}
        )
        legacy_batch = ImportBatch.objects.create(
            file=ContentFile(workbook_content, name="legacy.xlsx"),
            original_filename="legacy.xlsx",
            uploaded_by=self.admin,
        )

        response = self.client.post(
            reverse("upload"),
            {"file": self.upload(workbook_content)},
        )

        self.assertRedirects(response, reverse("upload"))
        legacy_batch.refresh_from_db()
        self.assertTrue(legacy_batch.content_sha256)
        self.assertEqual(ImportBatch.objects.count(), 1)
        self.assertFalse(MobileTheftRecord.objects.exists())

    def test_distinct_workbooks_can_import_repeated_request_ids(self):
        first_workbook = self.make_workbook(
            {"Request ID": "REQ-REPEATED", "IMEI": "490154203237518", "Brand": "One"}
        )
        second_workbook = self.make_workbook(
            {"Request ID": "REQ-REPEATED", "IMEI": "490154203237518", "Brand": "Two"}
        )

        for workbook_content in (first_workbook, second_workbook):
            response = self.client.post(
                reverse("upload"),
                {"file": self.upload(workbook_content)},
            )
            self.assertRedirects(response, reverse("upload"))

        self.assertEqual(
            MobileTheftRecord.objects.filter(request_id="REQ-REPEATED").count(),
            2,
        )
        self.assertEqual(ImportBatch.objects.count(), 2)
