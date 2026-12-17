from io import BytesIO

from django.contrib import admin, messages
from django.contrib.auth import get_user_model, password_validation
from django.contrib.admin.forms import AdminAuthenticationForm
from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import path
from django.utils import timezone
from openpyxl import Workbook

from .forms import DistrictPinCodeUploadForm
from .importer import import_pin_code_frame, read_frame
from .models import (
    AccountLockout,
    Announcement,
    AuditLog,
    District,
    DistrictAssignment,
    ImportBatch,
    ImportError,
    MobileTheftRecord,
    Notification,
    PinCode,
    PoliceStation,
    RecoveryHistory,
    UserProfile,
)


def _is_application_admin(request):
    user = request.user
    return user.is_superuser or (
        user.is_authenticated
        and user.is_active
        and UserProfile.objects.filter(
            user=user,
            role="ADMIN",
            is_active_profile=True,
        ).exists()
    )


class UserProfileAdminForm(forms.ModelForm):
    username = forms.CharField(max_length=150, label="Username")
    password = forms.CharField(
        label="Password",
        strip=False,
        widget=forms.PasswordInput,
    )

    class Meta:
        model = UserProfile
        exclude = ("user", "police_station")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["district"].queryset = District.objects.order_by(
            "-is_active", "state_name", "district_name"
        )
        self.fields["district"].empty_label = "No district assigned"

        if self.instance.pk:
            self.fields["username"].initial = self.instance.user.get_username()
            self.fields["username"].disabled = True
            if "password" in self.fields:
                self.fields["password"].required = False
                self.fields["password"].help_text = "Leave blank to keep the current password."

        category = (
            self.data.get(self.add_prefix("role"))
            if self.is_bound
            else self.initial.get("role", self.instance.role)
        )
        self.fields["district"].required = category == "DISTRICT"
        if self.fields["district"].required:
            self.fields["district"].error_messages["required"] = (
                "Select a district for this category."
            )

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        user_model = get_user_model()
        username_field = user_model.USERNAME_FIELD
        users = user_model._default_manager.filter(
            **{f"{username_field}__iexact": username}
        )
        if self.instance.pk:
            users = users.exclude(pk=self.instance.user_id)
        if users.exists():
            raise ValidationError("A user account with this username already exists.")
        return username

    def clean_password(self):
        password = self.cleaned_data.get("password")
        if password:
            user_model = get_user_model()
            username = self.cleaned_data.get("username")
            candidate = (
                self.instance.user
                if self.instance.pk
                else user_model(**{user_model.USERNAME_FIELD: username})
            )
            password_validation.validate_password(password, candidate)
        return password

    def clean(self):
        cleaned_data = super().clean()
        category = cleaned_data.get("role")
        district = cleaned_data.get("district")

        if category == "DISTRICT":
            if district is not None and not district.is_active:
                self.add_error("district", "Select an active district.")
        return cleaned_data

    def save(self, commit=True):
        profile = super().save(commit=False)
        user_model = get_user_model()
        username = self.cleaned_data["username"]
        password = self.cleaned_data.get("password")

        with transaction.atomic():
            if profile.pk:
                user = profile.user
                update_fields = []
                if password:
                    user.set_password(password)
                    update_fields.append("password")
                if update_fields:
                    user.save(update_fields=update_fields)
            else:
                user = user_model._default_manager.create_user(
                    **{user_model.USERNAME_FIELD: username},
                    password=password,
                    is_staff=profile.role == "ADMIN",
                )
                profile.user = user

            if commit:
                profile.save()
                self.save_m2m()

        return profile


class RoleManagedAdmin(admin.ModelAdmin):
    def _is_application_admin(self, request):
        return _is_application_admin(request)

    def has_module_permission(self, request):
        return super().has_module_permission(request) or self._is_application_admin(request)

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) or self._is_application_admin(request)

    def has_add_permission(self, request):
        return super().has_add_permission(request) or self._is_application_admin(request)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) or self._is_application_admin(request)


class AnnouncementAdmin(admin.ModelAdmin):
    list_display = ("title", "is_active", "created_at", "updated_at")
    list_filter = ("is_active",)
    search_fields = ("title", "message")
    readonly_fields = ("created_at", "updated_at")
    ordering = ("-created_at", "-pk")

    class Media:
        js = (
            "https://cdn.jsdelivr.net/npm/tinymce@7/tinymce.min.js",
            "admin/js/announcement-tinymce.js",
        )

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


class PinCodeInline(admin.TabularInline):
    model = PinCode
    extra = 1
    fields = ("pin_code", "source")

    def has_add_permission(self, request, obj=None):
        return super().has_add_permission(request, obj) or _is_application_admin(request)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) or _is_application_admin(request)


class DistrictAdmin(RoleManagedAdmin):
    inlines = (PinCodeInline,)
    list_display = ("district_name", "state_name", "is_active")
    list_filter = ("state_name", "is_active")
    search_fields = ("district_name", "state_name")
    ordering = ("state_name", "district_name", "pk")
    change_list_template = "admin/core/district/change_list.html"
    change_form_template = "admin/core/district/change_form.html"

    def get_urls(self):
        custom_urls = [
            path(
                "upload-pin-codes/",
                self.admin_site.admin_view(self.upload_pin_codes_view),
                name="core_district_upload_pin_codes",
            ),
            path(
                "pin-code-template.xlsx",
                self.admin_site.admin_view(self.pin_code_template_view),
                name="core_district_pin_code_template",
            ),
        ]
        return custom_urls + super().get_urls()

    def upload_pin_codes_view(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied

        if request.method == "POST":
            form = DistrictPinCodeUploadForm(request.POST, request.FILES)
            if form.is_valid():
                uploaded_file = form.cleaned_data["file"]
                try:
                    frame = read_frame(uploaded_file)
                    result = import_pin_code_frame(frame, uploaded_file.name)
                except ValueError as exc:
                    form.add_error("file", str(exc))
                else:
                    rejected = result["rejected"]
                    messages.success(
                        request,
                        (
                            f"Imported or updated {result['imported']} PIN code mapping(s): "
                            f"{result['imported'] - result['updated']} added, "
                            f"{result['updated']} updated."
                        ),
                    )
                    if result["imported"]:
                        messages.info(
                            request,
                            "Uploaded PIN mappings are marked verified automatically. "
                            "Confirm the source data is correct before uploading.",
                        )
                    else:
                        messages.info(
                            request,
                            "No valid PIN mapping rows were added or updated.",
                        )
                    if rejected:
                        messages.warning(
                            request,
                            f"Skipped {len(rejected)} row(s) with missing or invalid data.",
                        )
                        for row_number, reason in rejected[:20]:
                            messages.warning(request, f"Excel row {row_number}: {reason}")
                        if len(rejected) > 20:
                            messages.warning(request, "Only the first 20 skipped rows are shown.")
                    return redirect("admin:core_district_changelist")
        else:
            form = DistrictPinCodeUploadForm()

        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": "Upload District PIN Codes",
            "form": form,
        }
        return render(request, "admin/core/district/upload_pin_codes.html", context)

    def pin_code_template_view(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied

        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "District PIN Codes"
        worksheet.append(["State", "District", "Pincode"])
        worksheet.append(["Example State", "Example District", "000000"])
        worksheet["C2"].number_format = "@"
        for column, width in (("A", 24), ("B", 28), ("C", 16)):
            worksheet.column_dimensions[column].width = width

        output = BytesIO()
        workbook.save(output)
        response = HttpResponse(
            output.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = 'attachment; filename="district-pincode-template.xlsx"'
        return response


class UserProfileAdmin(RoleManagedAdmin):
    form = UserProfileAdminForm
    autocomplete_fields = ("district",)
    list_display = ("full_name", "user", "email", "role", "district", "police_station", "is_active_profile")
    list_filter = ("role", "district", "police_station", "is_active_profile")
    search_fields = ("full_name", "user__username", "phone", "email")
    list_select_related = ("user", "district", "police_station")
    readonly_fields = ("created_at", "updated_at")
    fieldsets = (
        ("Account", {"fields": ("username", "password", "role")}),
        (
            "Profile details",
            {"fields": ("full_name", "phone", "email", "district", "is_active_profile")},
        ),
        ("Timestamps", {"fields": ("created_at", "updated_at"), "classes": ("collapse",)}),
    )

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is None or request.user.is_superuser:
            return fieldsets
        return [
            (
                name,
                {
                    **options,
                    "fields": tuple(
                        field for field in options["fields"] if field != "password"
                    ),
                },
            )
            for name, options in fieldsets
        ]

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if obj is not None and not request.user.is_superuser:
            form.base_fields.pop("password", None)
        return form

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "district":
            kwargs["queryset"] = District.objects.order_by(
                "-is_active", "state_name", "district_name"
            )
            kwargs["help_text"] = "Required for the District category. Optional for other categories."
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class AccountLockoutAdmin(admin.ModelAdmin):
    list_display = ("user", "failed_attempts", "is_locked", "updated_at")
    list_display_links = None
    list_filter = ("is_locked",)
    search_fields = ("user__username",)
    fields = ("user", "failed_attempts", "is_locked", "updated_at")
    readonly_fields = ("user", "failed_attempts", "is_locked", "updated_at")
    actions = ("unlock_accounts",)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description="Unlock selected accounts and reset failed attempts")
    def unlock_accounts(self, request, queryset):
        if not request.user.is_superuser:
            raise PermissionDenied
        unlocked_count = queryset.filter(is_locked=True).update(
            failed_attempts=0,
            is_locked=False,
            updated_at=timezone.now(),
        )
        self.message_user(
            request,
            f"Unlocked {unlocked_count} account(s).",
            messages.SUCCESS,
        )


class PoliceStationAdmin(RoleManagedAdmin):
    list_display = ("station_name", "district", "is_active")
    list_filter = ("district", "is_active")
    search_fields = ("station_name", "district__district_name", "district__state_name")
    ordering = ("district__state_name", "district__district_name", "station_name", "pk")
    list_select_related = ("district",)


class PinCodeAdmin(RoleManagedAdmin):
    list_display = ("pin_code", "post_office_name", "district", "source", "verification_status")
    list_filter = ("verification_status", "district__state_name", "district")
    search_fields = (
        "pin_code",
        "post_office_name",
        "district__district_name",
        "district__state_name",
    )
    list_select_related = ("district",)
    list_per_page = 50
    list_max_show_all = 200
    ordering = ("pin_code", "district__state_name", "district__district_name", "pk")


class MobileTheftRecordAdmin(RoleManagedAdmin):
    list_display = ("request_id", "imei", "district", "police_station", "recovery_status")
    list_filter = ("recovery_status", "district", "police_station")
    search_fields = ("request_id", "imei")
    list_select_related = ("district", "police_station")


class RoleRestrictedAdminSite(admin.AdminSite):
    def has_permission(self, request):
        user = request.user
        if not user.is_authenticated or not user.is_active or not user.is_staff:
            return False
        if user.is_superuser:
            return True
        return UserProfile.objects.filter(
            user=user,
            role="ADMIN",
            is_active_profile=True,
        ).exists()


class TailwindAdminAuthenticationForm(AdminAuthenticationForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        input_class = (
            "w-full rounded-xl border border-slate-200 bg-white px-4 py-3 "
            "text-sm text-slate-900 outline-none transition "
            "focus:border-blue-600 focus:ring-4 focus:ring-blue-100"
        )
        self.fields["username"].widget.attrs.update(
            {
                "class": input_class,
                "autocomplete": "username",
                "autocapitalize": "none",
                "spellcheck": "false",
            }
        )
        self.fields["password"].widget.attrs.update(
            {
                "class": input_class,
                "autocomplete": "current-password",
            }
        )


class AuditLogAdmin(admin.ModelAdmin):
    list_per_page = 10
    list_display = ("created_at", "user", "action", "object_reference", "ip_address")
    list_filter = ("action", "created_at")
    search_fields = ("object_reference", "details", "user__username")
    readonly_fields = (
        "user",
        "action",
        "object_reference",
        "details",
        "ip_address",
        "created_at",
    )

    def has_module_permission(self, request):
        return True

    def has_add_permission(self, request):
        return False

    def has_view_permission(self, request, obj=None):
        return True

    def has_change_permission(self, request, obj=None):
        return True

    def has_delete_permission(self, request, obj=None):
        return False


admin_site = RoleRestrictedAdminSite(name="admin")
admin_site.login_form = TailwindAdminAuthenticationForm
admin_site.register(UserProfile, UserProfileAdmin)
admin_site.register(Announcement, AnnouncementAdmin)
admin_site.register(AccountLockout, AccountLockoutAdmin)
admin_site.register(District, DistrictAdmin)
admin_site.register(PoliceStation, PoliceStationAdmin)
admin_site.register(PinCode, PinCodeAdmin)
admin_site.register(MobileTheftRecord, MobileTheftRecordAdmin)
admin_site.register(
    [ImportBatch, ImportError, DistrictAssignment, RecoveryHistory, Notification]
)
admin_site.register(AuditLog, AuditLogAdmin)
