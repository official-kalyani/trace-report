import logging
from datetime import datetime
from functools import wraps
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import PasswordResetConfirmView
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST
from openpyxl import Workbook

from .forms import (
    ConfirmDeleteAllRecordsForm,
    ExcelUploadForm,
    RecoveryReportForm,
    RecoveryUpdateForm,
)
from .importer import (
    frame_fingerprint,
    import_frame,
    map_unassigned_records,
    read_frame,
)
from .models import (
    AccountLockout,
    Announcement,
    AuditLog,
    District,
    DistrictAssignment,
    ImportBatch,
    MobileTheftRecord,
    Notification,
    PinCode,
    RecoveryHistory,
    UserProfile,
)


logger = logging.getLogger(__name__)
MAX_FAILED_LOGIN_ATTEMPTS = 5


class SuperuserPasswordResetConfirmView(PasswordResetConfirmView):
    def get_user(self, uidb64):
        user = super().get_user(uidb64)
        if user is not None and not user.is_superuser:
            return None
        return user


def role_for_user(user):
    if user.is_superuser:
        return "ADMIN"
    profile = UserProfile.objects.filter(user=user, is_active_profile=True).first()
    return profile.role if profile else None


def records_for_user(user):
    records_qs = MobileTheftRecord.objects.all()
    if user.is_superuser:
        return records_qs
    profile = (
        UserProfile.objects.filter(user=user, is_active_profile=True)
        .select_related("district", "police_station")
        .first()
    )
    if profile is None:
        return records_qs.none()
    if profile.role == "DISTRICT":
        if not profile.district_id:
            return records_qs.none()
        return records_qs.filter(
            Q(district_id=profile.district_id, district__is_active=True)
            | Q(
                assignments__district_id=profile.district_id,
                assignments__officer=profile.user,
                assignments__is_current=True,
            )
        ).distinct()
    if profile.role == "POLICE_STATION":
        if not profile.police_station_id:
            return records_qs.none()
        return records_qs.filter(
            police_station_id=profile.police_station_id,
            police_station__is_active=True,
            police_station__district__is_active=True,
        )
    if profile.role in ("ADMIN", "VIEWER"):
        return records_qs
    return records_qs.none()


def is_admin(user):
    return role_for_user(user) == "ADMIN"


def role_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if role_for_user(request.user) not in roles:
                return HttpResponseForbidden("Your account is not permitted to access this page.")
            return view(request, *args, **kwargs)

        return login_required(wrapped)

    return decorator


def write_audit_log(request, action, object_reference="", details=""):
    AuditLog.objects.create(
        user=request.user,
        action=action,
        object_reference=str(object_reference),
        details=details,
        ip_address=request.META.get("REMOTE_ADDR") or None,
    )


def _find_login_user(username):
    user_model = get_user_model()
    try:
        return user_model._default_manager.get_by_natural_key(username)
    except user_model.DoesNotExist:
        return None


def _record_failed_login(user):
    with transaction.atomic():
        lockout, _ = AccountLockout.objects.get_or_create(user=user)
        lockout = AccountLockout.objects.select_for_update().get(pk=lockout.pk)
        if lockout.is_locked:
            return True

        lockout.failed_attempts += 1
        lockout.is_locked = lockout.failed_attempts >= MAX_FAILED_LOGIN_ATTEMPTS
        lockout.save(update_fields=("failed_attempts", "is_locked", "updated_at"))
        return lockout.is_locked


def login_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard")
    if request.method == "POST":
        username = request.POST.get("username", "")
        login_user = _find_login_user(username)
        lockout = (
            AccountLockout.objects.filter(user=login_user).first()
            if login_user is not None
            else None
        )
        if lockout and lockout.is_locked:
            messages.error(
                request,
                "This account is locked after five failed sign-in attempts. "
                "Contact a superadmin to unlock it.",
            )
            return render(request, "core/login.html")

        user = authenticate(
            request,
            username=username,
            password=request.POST.get("password"),
        )
        if user:
            AccountLockout.objects.filter(user=user).update(failed_attempts=0)
            login(request, user)
            AuditLog.objects.create(
                user=user,
                action="LOGIN",
                ip_address=request.META.get("REMOTE_ADDR") or None,
            )
            return redirect("dashboard")
        if login_user is not None and _record_failed_login(login_user):
            messages.error(
                request,
                "This account is locked after five failed sign-in attempts. "
                "Contact a superadmin to unlock it.",
            )
            return render(request, "core/login.html")
        messages.error(request, "Invalid username or password.")
    return render(request, "core/login.html")


def logout_view(request):
    if request.user.is_authenticated:
        write_audit_log(request, "LOGOUT")
    logout(request)
    return redirect("login")


@role_required("ADMIN", "DISTRICT", "POLICE_STATION", "VIEWER")
def dashboard(request):
    records_qs = records_for_user(request.user)
    visible_records, query, district_filter, status_filter, district_options, filter_query = (
        _filter_dashboard_records(request, records_qs)
    )
    paginator = Paginator(visible_records.order_by("-created_at", "-pk"), 20)
    page_obj = paginator.get_page(request.GET.get("page"))
    context = {
        "announcements": Announcement.objects.filter(is_active=True),
        "total": records_qs.count(),
        "recovered": records_qs.filter(recovery_status="RECOVERED").count(),
        "pending": records_qs.filter(recovery_status="NOT_RECOVERED").count(),
        "district_pending_data": (
            list(
                records_qs.filter(
                    recovery_status="NOT_RECOVERED",
                    district__isnull=False,
                )
                .values(
                    "district_id",
                    "district__district_name",
                    "district__state_name",
                )
                .annotate(pending=Count("id"))
                .order_by("district__district_name")
            )
            if request.user.is_superuser
            else []
        ),
        "tracking": records_qs.filter(recovery_status="UNDER_INVESTIGATION").count(),
        "recent": page_obj,
        "page_range": paginator.get_elided_page_range(page_obj.number),
        "q": query,
        "district_filter": district_filter,
        "status_filter": status_filter,
        "district_options": district_options,
        "filter_query": filter_query,
        "can_export_records": request.user.is_superuser or role_for_user(request.user) == "DISTRICT",
        "pending_district_mapping_count": (
            records_qs.exclude(assignments__is_current=True).distinct().count()
            if request.user.is_superuser
            else 0
        ),
    }
    return render(request, "core/dashboard.html", context)


@login_required
@require_POST
def map_district_records(request):
    if not request.user.is_superuser:
        return HttpResponseForbidden("Only a superadmin can map district records.")

    results = map_unassigned_records(request.user)
    skipped = sum(
        results[key]
        for key in (
            "skipped_pin",
            "skipped_district",
            "skipped_station",
            "skipped_officer",
        )
    )
    write_audit_log(
        request,
        "MAP_DISTRICT_RECORDS",
        details=(
            f"Mapped {results['mapped']} record(s); shared {results['shared']} "
            f"existing record(s) with {results['shared_users']} new district user(s); "
            f"skipped {skipped}."
        ),
    )

    if results["mapped"]:
        messages.success(
            request,
            f"Mapped {results['mapped']} record(s) to their district user(s).",
        )
    if results["shared"]:
        messages.success(
            request,
            (
                f"Shared {results['shared']} existing record(s) with "
                f"{results['shared_users']} newly registered district user(s). "
                "Existing assignments were not changed."
            ),
        )
    if not results["mapped"] and not results["shared"]:
        messages.info(request, "No records were eligible for district mapping.")

    if skipped:
        messages.warning(
            request,
            (
                f"Skipped {skipped} record(s): {results['skipped_pin']} had no unique "
                "verified active PIN mapping, "
                f"{results['skipped_district']} belonged to an inactive district, "
                f"{results['skipped_station']} had an inactive or mismatched police station, "
                f"and {results['skipped_officer']} had no active district user."
            ),
        )
    return redirect("dashboard")


def _filter_dashboard_records(request, records_qs):
    query = request.GET.get("q", "").strip()
    district_filter = request.GET.get("district", "").strip()
    status_filter = request.GET.get("status", "").strip()
    district_options = [
        (
            str(district_id),
            f"{district_name}, {state_name}",
        )
        for district_id, district_name, state_name in records_qs.filter(
            district__isnull=False
        )
        .order_by("district__state_name", "district__district_name")
        .values_list("district_id", "district__district_name", "district__state_name")
        .distinct()
    ]

    visible_records = records_qs.select_related("district")
    if query:
        visible_records = visible_records.filter(
            Q(request_id__icontains=query) | Q(imei__icontains=query)
        )

    if district_filter == "unmapped":
        visible_records = visible_records.filter(district__isnull=True)
    elif district_filter == "mapped":
        visible_records = visible_records.filter(district__isnull=False)
    elif district_filter:
        available_district_ids = {district_id for district_id, _ in district_options}
        if district_filter not in available_district_ids:
            messages.error(request, "The selected district is not available.")
            district_filter = ""
        else:
            visible_records = visible_records.filter(district_id=int(district_filter))

    valid_statuses = {"RECOVERED", "NOT_RECOVERED", "UNDER_INVESTIGATION"}
    if status_filter in valid_statuses:
        visible_records = visible_records.filter(recovery_status=status_filter)
    else:
        status_filter = ""

    filter_params = {}
    if query:
        filter_params["q"] = query
    if district_filter:
        filter_params["district"] = district_filter
    if status_filter:
        filter_params["status"] = status_filter

    return (
        visible_records,
        query,
        district_filter,
        status_filter,
        district_options,
        urlencode(filter_params),
    )


@login_required
def export_dashboard_excel(request):
    if not request.user.is_superuser and role_for_user(request.user) != "DISTRICT":
        return HttpResponseForbidden("Your account is not permitted to export records.")

    records_qs, _, _, _, _, _ = _filter_dashboard_records(
        request,
        records_for_user(request.user),
    )

    workbook = Workbook(write_only=True)
    worksheet = workbook.create_sheet("Mobile Theft Records")
    worksheet.append([
        "Request ID",
        "Reporting Number",
        "IMEI",
        "IMEI Valid",
        "Brand",
        "Model",
        "Number Used After Lost",
        "Alternate Number",
        "Latest Access After Lost",
        "Complainant Name",
        "Address",
        "PIN Code",
        "District",
        "Police Station",
        "State",
        "Recovery Status",
        "Recovery Date",
        "Recovery Remarks",
        "Created At",
        "Updated At",
    ])
    worksheet.freeze_panes = "A2"

    for record in records_qs.order_by("-created_at", "-pk").iterator(chunk_size=2000):
        values = (
            record.request_id,
            record.reporting_number,
            record.imei,
            "Yes" if record.imei_valid else "No",
            record.brand,
            record.model,
            record.number_used_after_lost,
            record.alternate_number,
            record.latest_access_after_lost,
            record.complainant_name,
            record.address,
            record.pin_code,
            record.district.district_name if record.district_id else "",
            record.police_station.station_name if record.police_station_id else "",
            record.state_name,
            record.get_recovery_status_display(),
            record.recovery_date,
            record.recovery_remarks,
            record.created_at,
            record.updated_at,
        )
        worksheet.append([_spreadsheet_value(value) for value in values])

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = 'attachment; filename="mobile-theft-records.xlsx"'
    workbook.save(response)
    return response


def _spreadsheet_value(value):
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            return timezone.localtime(value).replace(tzinfo=None)
        return value
    if isinstance(value, str) and value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return f"'{value}"
    return value


@role_required("ADMIN")
def upload_excel(request):
    form = ExcelUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        uploaded_file = form.cleaned_data["file"]
        try:
            frame = read_frame(uploaded_file)
        except ValueError as exc:
            messages.error(request, f"Import failed: {exc}")
            return redirect("upload")

        content_sha256 = frame_fingerprint(frame)
        if _find_previous_import(content_sha256):
            messages.error(
                request,
                "This spreadsheet data has already been uploaded. The duplicate upload was not imported.",
            )
            return redirect("upload")

        uploaded_file.seek(0)
        batch = ImportBatch(
            file=uploaded_file,
            original_filename=uploaded_file.name,
            uploaded_by=request.user,
            content_sha256=content_sha256,
        )
        try:
            with transaction.atomic():
                batch.save()
        except IntegrityError:
            if not ImportBatch.objects.filter(content_sha256=content_sha256).exists():
                raise
            if batch.file:
                batch.file.delete(save=False)
            messages.error(
                request,
                "This spreadsheet data has already been uploaded. The duplicate upload was not imported.",
            )
            return redirect("upload")

        try:
            with transaction.atomic():
                count = import_frame(frame, batch, request.user)
                batch.refresh_from_db()
                write_audit_log(
                    request,
                    "IMPORT",
                    batch.pk,
                    f"Imported {count} records; rejected {batch.rejected_rows}.",
                )
        except ValueError as exc:
            batch.file.delete(save=False)
            batch.delete()
            messages.error(request, f"Import failed: {exc}")
        else:
            messages.success(
                request,
                f"Import complete: {count} records imported; {batch.rejected_rows} rejected.",
            )
            return redirect("upload")

    batches = ImportBatch.objects.order_by("-created_at")[:20]
    return render(request, "core/upload.html", {"form": form, "batches": batches})


def _find_previous_import(content_sha256):
    existing_batch = ImportBatch.objects.filter(content_sha256=content_sha256).first()
    if existing_batch:
        return existing_batch

    legacy_batches = ImportBatch.objects.filter(content_sha256__isnull=True).exclude(file="")
    for batch in legacy_batches.order_by("pk").iterator():
        file_opened = False
        try:
            batch.file.open("rb")
            file_opened = True
            previous_frame = read_frame(batch.file)
        except (OSError, ValueError) as exc:
            logger.warning(
                "Could not fingerprint stored file for import batch %s: %s",
                batch.pk,
                exc,
            )
            continue
        finally:
            if file_opened:
                batch.file.close()

        previous_sha256 = frame_fingerprint(previous_frame)
        existing_batch = ImportBatch.objects.filter(content_sha256=previous_sha256).first()
        if previous_sha256 == content_sha256:
            if existing_batch:
                return existing_batch
            batch.content_sha256 = previous_sha256
            batch.save(update_fields=["content_sha256"])
            return batch
        if not existing_batch:
            batch.content_sha256 = previous_sha256
            batch.save(update_fields=["content_sha256"])
    return None


@role_required("ADMIN")
@require_POST
def delete_upload(request, batch_id):
    batch = get_object_or_404(ImportBatch, pk=batch_id)
    batch_id = batch.pk
    original_filename = batch.original_filename
    storage = batch.file.storage
    stored_file_name = batch.file.name

    with transaction.atomic():
        batch.delete()
        write_audit_log(
            request,
            "DELETE_UPLOAD",
            batch_id,
            f"Deleted upload {original_filename}; imported records were retained.",
        )

    try:
        if stored_file_name:
            storage.delete(stored_file_name)
    except OSError as exc:
        logger.warning(
            "Could not delete uploaded file %s after deleting batch %s: %s",
            stored_file_name,
            batch_id,
            exc,
        )
        messages.error(
            request,
            f"The upload entry for {original_filename} was deleted, but its file could not be removed from storage.",
        )
    else:
        messages.success(
            request,
            f"Upload {original_filename} was deleted. Its imported records were kept.",
        )
    return redirect("upload")


@role_required("ADMIN", "DISTRICT", "POLICE_STATION", "VIEWER")
def records(request):
    records_qs = records_for_user(request.user).select_related("district", "police_station").order_by(
        "-created_at", "-pk"
    )
    query = request.GET.get("q", "").strip()
    if query:
        records_qs = records_qs.filter(
            Q(request_id__icontains=query)
            | Q(imei__icontains=query)
            | Q(complainant_name__icontains=query)
            | Q(pin_code__icontains=query)
        )
    paginator = Paginator(records_qs, 10)
    page_obj = paginator.get_page(request.GET.get("page"))
    return render(
        request,
        "core/records.html",
        {
            "records": page_obj,
            "page_range": paginator.get_elided_page_range(page_obj.number),
            "q": query,
            "can_delete_records": role_for_user(request.user) == "ADMIN",
        },
    )


@role_required("ADMIN")
@require_http_methods(["GET", "POST"])
def delete_record(request, pk):
    record = get_object_or_404(MobileTheftRecord.objects.all(), pk=pk)
    if request.method == "POST":
        if request.POST.get("confirm") != "yes":
            return render(request, "core/confirm_delete_record.html", {"record": record})
        request_id = record.request_id
        with transaction.atomic():
            record.delete()
            write_audit_log(
                request,
                "DELETE_RECORD",
                request_id,
                "Permanently deleted record and its related recovery history and assignments.",
            )
        messages.success(request, f"Record {request_id} was permanently deleted.")
        return redirect("records")

    return render(request, "core/confirm_delete_record.html", {"record": record})


@role_required("ADMIN")
@require_http_methods(["GET", "POST"])
def delete_all_records(request):
    form = ConfirmDeleteAllRecordsForm(request.POST or None)
    record_count = MobileTheftRecord.objects.count()
    batch_count = ImportBatch.objects.count()
    if request.method == "POST" and form.is_valid():
        files_to_delete = []
        with transaction.atomic():
            record_count = MobileTheftRecord.objects.count()
            batches = list(ImportBatch.objects.only("file"))
            batch_count = len(batches)
            files_to_delete = [
                (batch.file.storage, batch.file.name)
                for batch in batches
                if batch.file
            ]

            if record_count:
                MobileTheftRecord.objects.all().delete()
            if batch_count:
                ImportBatch.objects.all().delete()
            if record_count or batch_count:
                write_audit_log(
                    request,
                    "DELETE_ALL_RECORDS",
                    "ALL RECORDS",
                    f"Permanently deleted {record_count} records and {batch_count} import batches, "
                    "including upload history and related recovery history and assignments.",
                )

        failed_file_deletions = 0
        for storage, file_name in files_to_delete:
            try:
                storage.delete(file_name)
            except OSError as exc:
                failed_file_deletions += 1
                logger.warning(
                    "Could not delete uploaded file %s after clearing import batches: %s",
                    file_name,
                    exc,
                )

        if record_count or batch_count:
            messages.success(
                request,
                f"Deleted {record_count} records and {batch_count} import batches and their upload history.",
            )
            if failed_file_deletions:
                messages.warning(
                    request,
                    f"{failed_file_deletions} uploaded file(s) could not be removed from storage.",
                )
        else:
            messages.info(request, "There were no records or uploads to delete.")
        return redirect("records")

    return render(
        request,
        "core/confirm_delete_all_records.html",
        {"form": form, "record_count": record_count, "batch_count": batch_count},
    )


@role_required("ADMIN", "DISTRICT", "POLICE_STATION", "VIEWER")
def record_detail(request, pk):
    records_qs = records_for_user(request.user).select_related("district", "police_station")
    record = get_object_or_404(records_qs, pk=pk)
    history = record.recovery_history.select_related("updated_by").order_by("-created_at")[:20]
    can_report_recovery = role_for_user(request.user) in {
        "ADMIN",
        "DISTRICT",
        "POLICE_STATION",
    }
    return render(
        request,
        "core/detail.html",
        {
            "record": record,
            "history": history,
            "can_report_recovery": can_report_recovery,
            "recovery_form": RecoveryReportForm(),
        },
    )


@role_required("ADMIN")
def assignments(request):
    assignment_qs = DistrictAssignment.objects.select_related(
        "record", "officer", "district"
    ).order_by("-assigned_at")
    return render(request, "core/assignments.html", {"assignments": assignment_qs[:300]})


@role_required("ADMIN")
@require_POST
def update_assignment(request, pk):
    assignment_qs = DistrictAssignment.objects.select_related("record", "officer")
    assignment_qs = assignment_qs.filter(is_current=True)
    assignment = get_object_or_404(assignment_qs, pk=pk)
    form = RecoveryUpdateForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Recovery update was not saved: " + form.errors.as_text())
        return redirect("assignments")

    status = form.cleaned_data["status"]
    with transaction.atomic():
        assignment = DistrictAssignment.objects.select_for_update().select_related("record").get(
            pk=assignment.pk
        )
        record = assignment.record
        old_status = record.recovery_status
        record.recovery_status = status
        record.recovery_remarks = form.cleaned_data["remarks"]
        if status == "RECOVERED":
            record.recovery_date = form.cleaned_data["recovery_date"] or timezone.localdate()
        record.save(
            update_fields=[
                "recovery_status",
                "recovery_remarks",
                "recovery_date",
                "updated_at",
            ]
        )
        RecoveryHistory.objects.create(
            record=record,
            assignment=assignment,
            old_status=old_status,
            new_status=status,
            recovery_date=record.recovery_date,
            remarks=record.recovery_remarks,
            updated_by=request.user,
        )
        if assignment.acknowledgement_status == "PENDING":
            assignment.acknowledgement_status = "ACKNOWLEDGED"
            assignment.acknowledged_at = timezone.now()
            assignment.save(update_fields=["acknowledgement_status", "acknowledged_at"])
        write_audit_log(
            request,
            "RECOVERY_STATUS_UPDATE",
            record.request_id,
            f"Assignment {assignment.pk}: {old_status} -> {status}; "
            f"recovery date: {record.recovery_date or 'not set'}.",
        )
    messages.success(request, "Recovery status updated.")
    return redirect("assignments")


@role_required("ADMIN", "DISTRICT", "POLICE_STATION")
@require_POST
def mark_record_recovered(request, pk):
    form = RecoveryReportForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Recovery report was not saved: " + form.errors.as_text())
        return redirect("record_detail", pk=pk)

    with transaction.atomic():
        record = get_object_or_404(
            records_for_user(request.user).select_for_update(),
            pk=pk,
        )
        if record.recovery_status == "RECOVERED":
            messages.info(request, "This record is already marked as recovered.")
            return redirect("record_detail", pk=pk)

        old_status = record.recovery_status
        record.recovery_status = "RECOVERED"
        record.recovery_date = form.cleaned_data["recovery_date"] or timezone.localdate()
        record.recovery_remarks = form.cleaned_data["remarks"]
        record.save(
            update_fields=[
                "recovery_status",
                "recovery_date",
                "recovery_remarks",
                "updated_at",
            ]
        )
        RecoveryHistory.objects.create(
            record=record,
            old_status=old_status,
            new_status=record.recovery_status,
            recovery_date=record.recovery_date,
            remarks=record.recovery_remarks,
            updated_by=request.user,
        )
        write_audit_log(
            request,
            "RECOVERY_STATUS_UPDATE",
            record.request_id,
            f"{old_status} -> RECOVERED; recovery date: {record.recovery_date}.",
        )
    messages.success(request, "Record marked as recovered.")
    return redirect("record_detail", pk=pk)


@role_required("ADMIN", "DISTRICT", "VIEWER")
def notifications(request):
    items = Notification.objects.filter(user=request.user).order_by("-created_at")[:200]
    return render(request, "core/notifications.html", {"notifications": items})


@role_required("ADMIN", "DISTRICT", "VIEWER")
@require_POST
def mark_notification_read(request, pk):
    notification = get_object_or_404(Notification, pk=pk, user=request.user)
    if not notification.is_read:
        notification.is_read = True
        notification.save(update_fields=["is_read"])
    return redirect("notifications")


@role_required("ADMIN")
def pin_master(request):
    pins = PinCode.objects.select_related("district").order_by("pin_code")[:500]
    return render(request, "core/pins.html", {"pins": pins})


@role_required("ADMIN")
def officers(request):
    profiles = UserProfile.objects.select_related(
        "user", "district", "police_station"
    ).all()
    query = request.GET.get("q", "").strip()
    role_filter = request.GET.get("role", "")
    district_filter = request.GET.get("district", "")
    status_filter = request.GET.get("status", "")

    if query:
        profiles = profiles.filter(
            Q(full_name__icontains=query)
            | Q(user__username__icontains=query)
            | Q(email__icontains=query)
        )
    if role_filter in dict(UserProfile.ROLE_CHOICES):
        profiles = profiles.filter(role=role_filter)
    if district_filter:
        profiles = profiles.filter(district_id=district_filter)
    if status_filter == "active":
        profiles = profiles.filter(is_active_profile=True)
    elif status_filter == "inactive":
        profiles = profiles.filter(is_active_profile=False)

    paginator = Paginator(profiles.order_by("full_name", "user__username"), 10)
    page_obj = paginator.get_page(request.GET.get("page"))
    return render(
        request,
        "core/officers.html",
        {
            "profiles": page_obj,
            "page_range": paginator.get_elided_page_range(page_obj.number),
            "q": query,
            "role_filter": role_filter,
            "district_filter": district_filter,
            "status_filter": status_filter,
            "role_choices": UserProfile.ROLE_CHOICES,
            "district_options": District.objects.order_by("district_name"),
        },
    )


@role_required("ADMIN", "VIEWER")
def reports(request):
    records_qs, filters = _filtered_report_records(request)
    by_district = (
        records_qs.values("district__district_name", "district__state_name")
        .annotate(
            total=Count("id"),
            recovered=Count(
                "id",
                filter=Q(recovery_status="RECOVERED"),
            ),
        )
        .order_by("-recovered", "-total", "district__state_name", "district__district_name")
    )
    paginator = Paginator(by_district, 10)
    page_obj = paginator.get_page(request.GET.get("page"))
    recovered_records = records_qs.filter(recovery_status="RECOVERED")
    return render(
        request,
        "core/reports.html",
        {
            "bydistrict": page_obj,
            "page_range": paginator.get_elided_page_range(page_obj.number),
            "total": records_qs.count(),
            "total_recovered": recovered_records.count(),
            "recovered_district_count": (
                recovered_records.filter(district__isnull=False)
                .values("district_id")
                .distinct()
                .count()
            ),
            "recovered_districts": (
                recovered_records.filter(district__isnull=False)
                .values("district_id", "district__district_name", "district__state_name")
                .annotate(recovered=Count("id"))
                .order_by("district__state_name", "district__district_name")
            ),
            **filters,
        },
    )


def _filtered_report_records(request):
    records_qs = records_for_user(request.user)
    query = request.GET.get("q", "").strip()
    state_filter = request.GET.get("state", "").strip()
    district_filter = request.GET.get("district", "").strip()

    if query:
        records_qs = records_qs.filter(
            Q(district__district_name__icontains=query)
            | Q(district__state_name__icontains=query)
        )
    if state_filter:
        records_qs = records_qs.filter(district__state_name=state_filter)
    if district_filter == "unmapped":
        records_qs = records_qs.filter(district__isnull=True)
    elif district_filter:
        records_qs = records_qs.filter(district_id=district_filter)

    state_options = (
        records_for_user(request.user)
        .exclude(district__state_name="")
        .values_list("district__state_name", flat=True)
        .distinct()
        .order_by("district__state_name")
    )
    district_options = (
        records_for_user(request.user)
        .filter(district__isnull=False)
        .values_list("district_id", "district__district_name", "district__state_name")
        .distinct()
        .order_by("district__district_name", "district__state_name")
    )
    filter_params = request.GET.copy()
    filter_params.pop("page", None)
    return records_qs, {
        "q": query,
        "state_filter": state_filter,
        "district_filter": district_filter,
        "state_options": state_options,
        "district_options": district_options,
        "filter_query": filter_params.urlencode(),
    }


def _unique_excel_sheet_title(label, used_titles):
    invalid_characters = set("[]:*?/\\")
    base = "".join(
        "_" if character in invalid_characters else character
        for character in label
    ).strip(" '")
    base = base or "District"

    suffix = 1
    while True:
        suffix_text = "" if suffix == 1 else f" ({suffix})"
        title = f"{base[:31 - len(suffix_text)]}{suffix_text}"
        normalized_title = title.casefold()
        if normalized_title not in used_titles:
            used_titles.add(normalized_title)
            return title
        suffix += 1


@role_required("ADMIN", "VIEWER")
def export_recovered_by_district_excel(request):
    filtered_records, _ = _filtered_report_records(request)
    recovered_records = filtered_records.filter(recovery_status="RECOVERED").select_related("district")
    grouped_counts = (
        recovered_records.values("district__district_name", "district__state_name")
        .annotate(recovered=Count("id"))
        .order_by("-recovered", "district__state_name", "district__district_name")
    )
    total_recovered = recovered_records.count()
    recovered_district_count = (
        recovered_records.filter(district__isnull=False)
        .values("district_id")
        .distinct()
        .count()
    )

    workbook = Workbook(write_only=True)
    summary = workbook.create_sheet("Summary")
    summary.append(["Total recovered mobiles", total_recovered])
    summary.append(["Districts with recovered mobiles", recovered_district_count])
    summary.append([])
    summary.append(["District", "State", "Recovered Mobiles"])
    for row in grouped_counts:
        summary.append(
            [
                row["district__district_name"] or "Unmapped",
                row["district__state_name"] or "",
                row["recovered"],
            ]
        )
    summary.freeze_panes = "A4"

    headers = [
        "Request ID",
        "IMEI",
        "Brand",
        "Model",
        "PIN Code",
        "District",
        "State",
        "Recovery Date",
        "Recovery Remarks",
    ]
    used_titles = {"summary"}
    district_sheets = {}
    for record in recovered_records.order_by(
        "district__state_name",
        "district__district_name",
        "request_id",
        "pk",
    ).iterator(chunk_size=2000):
        district_id = record.district_id
        if district_id not in district_sheets:
            district_name = record.district.district_name if record.district_id else "Unmapped"
            state_name = record.district.state_name if record.district_id else ""
            sheet_label = (
                f"{district_name} - {state_name}"
                if state_name
                else district_name
            )
            worksheet = workbook.create_sheet(
                _unique_excel_sheet_title(sheet_label, used_titles)
            )
            worksheet.append(headers)
            worksheet.freeze_panes = "A2"
            district_sheets[district_id] = worksheet

        values = (
            record.request_id,
            record.imei,
            record.brand,
            record.model,
            record.pin_code,
            record.district.district_name if record.district_id else "",
            record.district.state_name if record.district_id else record.state_name,
            record.recovery_date,
            record.recovery_remarks,
        )
        district_sheets[district_id].append(
            [_spreadsheet_value(value) for value in values]
        )

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = (
        'attachment; filename="recovered-mobiles-by-district.xlsx"'
    )
    workbook.save(response)
    return response
