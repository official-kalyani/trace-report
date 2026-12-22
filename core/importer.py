import csv
import hashlib
import io
import json
import logging
import re
import zipfile

import pandas as pd
from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from smtplib import SMTPException
from xlrd.biffh import XLRDError
from openpyxl import load_workbook

from .models import (
    District,
    DistrictAssignment,
    ImportError as ImportErrorRecord,
    MobileTheftRecord,
    Notification,
    PinCode,
    PoliceStation,
    UserProfile,
)

logger = logging.getLogger(__name__)


def _send_district_email(recipient, district_name, subject, message):
    if not all(
        (
            settings.EMAIL_HOST,
            settings.EMAIL_HOST_USER,
            settings.EMAIL_HOST_PASSWORD,
            settings.DEFAULT_FROM_EMAIL,
        )
    ):
        logger.info(
            "Email notification skipped for district %s because SMTP settings are incomplete.",
            district_name,
        )
        return

    try:
        sent_count = send_mail(
            subject,
            message,
            settings.DEFAULT_FROM_EMAIL,
            [recipient],
            fail_silently=False,
        )
    except (OSError, SMTPException) as exc:
        logger.warning(
            "Email notification failed for district %s: %s",
            district_name,
            exc,
        )
    else:
        if sent_count != 1:
            logger.warning(
                "Email backend did not send the district %s import notification.",
                district_name,
            )


def _send_district_import_email(recipient, district_name, record_count):
    _send_district_email(
        recipient,
        district_name,
        f"New records for {district_name}",
        (
            f"An Excel import added {record_count} new record(s) to the "
            f"{district_name} district dashboard. Sign in to the case management "
            "system to review them."
        ),
    )


def _send_district_mapping_email(
    recipient,
    district_name,
    mapped_count,
    shared_count=0,
):
    details = []
    if mapped_count:
        details.append(
            f"{mapped_count} unassigned record(s) were assigned to your district dashboard."
        )
    if shared_count:
        details.append(
            f"{shared_count} existing record(s) assigned to other officers are also "
            "available on your dashboard; their assignments were not changed."
        )
    _send_district_email(
        recipient,
        district_name,
        f"District records available for {district_name}",
        (
            " ".join(details)
            + " Sign in to the case management system to review them."
        ),
    )


ALIASES = {
    "request id": ["request id", "request_id", "requestid"],
    "reporting num": ["reporting num", "reporting number", "reporting_num"],
    "imei": ["imei", "imei number"],
    "brand": ["brand", "make"],
    "model": ["model", "device model"],
    "num used after lost": ["num used after lost", "number used after lost", "used number"],
    "alternate number": ["alternate number", "alternate_number"],
    "latest access after lost": ["latest access after lost", "latest access"],
    "name": ["name", "complainant name"],
    "address": ["address"],
    "pin code": ["pin code", "pincode", "pin"],
    "police station": ["police station", "station"],
}


def normalize(value):
    return " ".join(str(value).strip().lower().replace("_", " ").split())


def _districts_from_verified_mappings(mappings):
    districts_by_id = {
        mapping.district_id: mapping.district
        for mapping in mappings
    }
    return list(districts_by_id.values())


def file_sha256(uploaded_file, chunk_size=1024 * 1024):
    """Hash the original file incrementally without loading it into RAM."""
    digest = hashlib.sha256()
    uploaded_file.seek(0)
    for chunk in uploaded_file.chunks(chunk_size):
        digest.update(chunk)
    uploaded_file.seek(0)
    return digest.hexdigest()


def _iter_upload_rows(uploaded_file):
    """Yield (headers, row_number, values) while streaming an upload."""
    name = uploaded_file.name.lower()
    uploaded_file.seek(0)

    if name.endswith('.xlsx') or name.endswith('.xlsm'):
        workbook = load_workbook(
            uploaded_file,
            read_only=True,
            data_only=True,
            keep_links=False,
        )
        try:
            sheet = workbook.active
            rows = sheet.iter_rows(values_only=True)
            headers = next(rows, None)
            if not headers:
                raise ValueError('The Excel file contains no header row.')
            headers = [str(value).strip() if value is not None else '' for value in headers]
            yield headers, 1, None
            for row_number, values in enumerate(rows, start=2):
                yield headers, row_number, values
        finally:
            workbook.close()
        return

    if name.endswith('.csv'):
        # UploadedFile may be an in-memory or temporary upload. TextIOWrapper
        # streams decoding; detach it so Django retains ownership of the file.
        uploaded_file.seek(0)
        text_file = io.TextIOWrapper(uploaded_file, encoding='utf-8-sig', newline='')
        try:
            reader = csv.reader(text_file)
            headers = next(reader, None)
            if not headers:
                raise ValueError('The CSV file contains no header row.')
            headers = [str(value).strip() for value in headers]
            yield headers, 1, None
            for row_number, values in enumerate(reader, start=2):
                yield headers, row_number, values
        except UnicodeDecodeError as exc:
            raise ValueError('CSV must be saved as UTF-8.') from exc
        finally:
            try:
                text_file.detach()
            except Exception:
                pass
            uploaded_file.seek(0)
        return

    if name.endswith('.xls'):
        raise ValueError(
            'The memory-efficient importer supports .xlsx, .xlsm and .csv files. '
            'Please save this workbook as .xlsx and upload it again.'
        )

    raise ValueError('Unsupported file type. Upload an .xlsx, .xlsm or .csv file.')


def read_frame(uploaded_file):
    """Legacy helper retained for other callers; avoid using for large uploads."""
    name = uploaded_file.name.lower()
    try:
        if name.endswith('.csv'):
            return pd.read_csv(uploaded_file, dtype=str).fillna('')
        if name.endswith('.xls'):
            return pd.read_excel(uploaded_file, dtype=str, engine='xlrd').fillna('')
        return pd.read_excel(uploaded_file, dtype=str, engine='openpyxl').fillna('')
    except (
        ImportError, OSError, UnicodeDecodeError, ValueError, XLRDError,
        zipfile.BadZipFile, pd.errors.EmptyDataError, pd.errors.ParserError,
    ) as exc:
        raise ValueError(f'Unable to read the uploaded file: {exc}') from exc


def _parse_latest_access(value):
    if not value:
        return None

    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        raise ValueError("Latest access after lost is not a valid date and time.")

    result = parsed.to_pydatetime()
    if timezone.is_naive(result):
        result = timezone.make_aware(result, timezone.get_current_timezone())
    return result


@transaction.atomic
def import_uploaded_file(uploaded_file, batch, user, batch_size=100):
    """Stream XLSX/CSV rows and import them in small database batches."""
    row_iterator = iter(_iter_upload_rows(uploaded_file))
    try:
        headers, _, _ = next(row_iterator)
    except StopIteration:
        raise ValueError('The uploaded file is empty.')

    columns = {normalize(column): index for index, column in enumerate(headers) if column}
    mapping = {}
    for canonical, aliases in ALIASES.items():
        for alias in aliases:
            normalized = normalize(alias)
            if normalized in columns:
                mapping[canonical] = columns[normalized]
                break

    missing = [required for required in ('request id', 'imei') if required not in mapping]
    if missing:
        raise ValueError('Missing required columns: ' + ', '.join(missing))

    imported = 0
    total_rows = 0
    rejected_rows = 0
    officer_notifications = {}
    pin_cache = {}
    station_cache = {}
    officer_cache = {}
    records_to_create = []
    errors_to_create = []

    def cell(row, key):
        index = mapping.get(key)
        if index is None or index >= len(row) or row[index] is None:
            return ''
        value = row[index]
        if hasattr(value, 'strip'):
            return value.strip()
        return str(value).strip()

    def flush_errors():
        nonlocal errors_to_create
        if errors_to_create:
            ImportErrorRecord.objects.bulk_create(errors_to_create, batch_size=batch_size)
            errors_to_create = []

    def flush_records():
        nonlocal records_to_create, imported
        if not records_to_create:
            return
        created_records = MobileTheftRecord.objects.bulk_create(
            records_to_create, batch_size=batch_size
        )
        # Django/PostgreSQL populates primary keys for bulk_create. Keep related
        # assignment creation after record insertion to preserve FK relationships.
        for record in created_records:
            districts = record._import_districts
            for district in districts:
                officer_profile = officer_cache.get(district.pk)
                if officer_profile is None and district.pk not in officer_cache:
                    officer_profile = (
                        UserProfile.objects.filter(
                            role='DISTRICT', district=district,
                            is_active_profile=True, user__is_active=True,
                        ).select_related('user').order_by('-created_at', '-pk').first()
                    )
                    officer_cache[district.pk] = officer_profile
                if officer_profile:
                    DistrictAssignment.objects.create(
                        record=record,
                        officer=officer_profile.user,
                        district=district,
                        assigned_by=user,
                        recovery_status_at_forwarding=record.recovery_status,
                    )
                    notification = officer_notifications.get(officer_profile.user_id)
                    if notification is None:
                        officer_notifications[officer_profile.user_id] = [
                            officer_profile.user, district.district_name, 1,
                            officer_profile.email or officer_profile.user.email,
                        ]
                    else:
                        notification[2] += 1
                else:
                    logger.warning(
                        'Imported record %s mapped to district %s but no active district officer was found.',
                        record.pk, district.pk,
                    )
        imported += len(created_records)
        records_to_create = []

    for headers, row_number, row in row_iterator:
        if row is None:
            continue
        total_rows += 1
        raw_data = {
            str(header): ('' if index >= len(row) or row[index] is None else str(row[index]))
            for index, header in enumerate(headers)
        }
        request_id = cell(row, 'request id')
        imei = re.sub(r'\D', '', cell(row, 'imei'))

        def reject(reason):
            nonlocal rejected_rows
            errors_to_create.append(ImportErrorRecord(
                batch=batch, row_number=row_number, request_id=request_id,
                reason=reason, raw_data=raw_data,
            ))
            rejected_rows += 1
            if len(errors_to_create) >= batch_size:
                flush_errors()

        if not request_id:
            reject('Request ID is missing')
            continue
        if not imei:
            reject('IMEI is missing')
            continue

        pin_value = cell(row, 'pin code')
        if pin_value and not re.fullmatch(r'\d{6}', pin_value):
            reject('PIN code must contain exactly six digits')
            continue

        try:
            latest_access = _parse_latest_access(cell(row, 'latest access after lost'))
        except ValueError as exc:
            reject(str(exc))
            continue

        candidate_districts = []
        district = None
        if pin_value:
            if pin_value not in pin_cache:
                verified_pins = list(PinCode.objects.filter(
                    pin_code=pin_value,
                    verification_status='VERIFIED',
                    district__is_active=True,
                ).select_related('district'))
                pin_cache[pin_value] = _districts_from_verified_mappings(verified_pins)
            candidate_districts = pin_cache[pin_value]
            district = candidate_districts[0] if len(candidate_districts) == 1 else None

        station_name = cell(row, 'police station')
        police_station = None
        if station_name:
            if district is None:
                reject('A verified active PIN mapping is required to map the police station')
                continue
            station_key = (district.pk, station_name.casefold())
            if station_key not in station_cache:
                station_cache[station_key] = PoliceStation.objects.filter(
                    district=district, station_name__iexact=station_name,
                    is_active=True,
                ).first()
            police_station = station_cache[station_key]
            if police_station is None:
                reject('Police station was not found in the mapped district')
                continue

        record = MobileTheftRecord(
            request_id=request_id,
            reporting_number=cell(row, 'reporting num'),
            imei=imei,
            imei_valid=(len(imei) == 15),
            brand=cell(row, 'brand'),
            model=cell(row, 'model'),
            number_used_after_lost=cell(row, 'num used after lost'),
            alternate_number=cell(row, 'alternate number'),
            latest_access_after_lost=latest_access,
            complainant_name=cell(row, 'name'),
            address=cell(row, 'address'),
            pin_code=pin_value,
            district=district,
            police_station=police_station,
            state_name=district.state_name if district else '',
            import_batch=batch,
        )
        record._import_districts = [district] if district else candidate_districts
        records_to_create.append(record)

        if len(records_to_create) >= batch_size:
            flush_records()
            flush_errors()

    flush_records()
    flush_errors()

    for officer, district_name, record_count, email in officer_notifications.values():
        Notification.objects.create(
            user=officer,
            message=(
                f'Import complete: {record_count} new record(s) are available '
                f'on your {district_name} dashboard.'
            ),
        )
        if email:
            transaction.on_commit(
                lambda email=email, district_name=district_name, record_count=record_count: (
                    _send_district_import_email(email, district_name, record_count)
                )
            )
        else:
            logger.info(
                'District officer %s has no email address; in-app notification was created.',
                officer.pk,
            )

    batch.total_rows = total_rows
    batch.imported_rows = imported
    batch.rejected_rows = rejected_rows
    batch.save(update_fields=['total_rows', 'imported_rows', 'rejected_rows'])
    return imported



@transaction.atomic
def map_unassigned_records(user):
    current_assignments = DistrictAssignment.objects.filter(
        record_id=OuterRef("pk"),
        is_current=True,
    )
    records = (
        MobileTheftRecord.objects.annotate(
            has_current_assignment=Exists(current_assignments)
        )
        .filter(has_current_assignment=False)
        .select_related("district", "police_station")
        .order_by("pk")
    )
    results = {
        "mapped": 0,
        "shared": 0,
        "shared_users": 0,
        "skipped_pin": 0,
        "skipped_district": 0,
        "skipped_station": 0,
        "skipped_officer": 0,
    }
    verified_mappings_by_pin = {}
    officer_by_district = {}
    officer_notifications = {}

    for record in records.iterator(chunk_size=1000):
        district = record.district
        if district is None:
            if record.pin_code not in verified_mappings_by_pin:
                verified_mappings_by_pin[record.pin_code] = list(
                    PinCode.objects.filter(
                        pin_code=record.pin_code,
                        verification_status="VERIFIED",
                        district__is_active=True,
                    ).select_related("district")
                )
            candidate_districts = _districts_from_verified_mappings(
                verified_mappings_by_pin[record.pin_code]
            )
            if not candidate_districts:
                results["skipped_pin"] += 1
                continue
            district = candidate_districts[0] if len(candidate_districts) == 1 else None
        elif not district.is_active:
            results["skipped_district"] += 1
            continue

        if record.police_station_id and district is not None and (
            not record.police_station.is_active
            or record.police_station.district_id != district.pk
        ):
            results["skipped_station"] += 1
            continue

        if record.district_id is None and district is not None:
            record.district = district
            record.state_name = district.state_name
            record.save(update_fields=("district", "state_name", "updated_at"))

        districts_to_assign = (
            [district] if district is not None else candidate_districts
        )
        assigned = False
        for target_district in districts_to_assign:
            if target_district.pk not in officer_by_district:
                officer_by_district[target_district.pk] = (
                    UserProfile.objects.filter(
                        role="DISTRICT",
                        district=target_district,
                        is_active_profile=True,
                        user__is_active=True,
                    )
                    .select_related("user")
                    .order_by("-created_at", "-pk")
                    .first()
                )
            officer_profile = officer_by_district[target_district.pk]
            if officer_profile is None:
                results["skipped_officer"] += 1
                continue

            DistrictAssignment.objects.create(
                record=record,
                officer=officer_profile.user,
                district=target_district,
                assigned_by=user,
                recovery_status_at_forwarding=record.recovery_status,
            )
            assigned = True

            notification = officer_notifications.get(officer_profile.user_id)
            if notification is None:
                notification = {
                    "user": officer_profile.user,
                    "district_name": target_district.district_name,
                    "mapped_count": 0,
                    "shared_count": 0,
                    "email": officer_profile.email or officer_profile.user.email,
                }
                officer_notifications[officer_profile.user_id] = notification
            notification["mapped_count"] += 1

        if assigned:
            results["mapped"] += 1

    active_officers = (
        UserProfile.objects.filter(
            role="DISTRICT",
            is_active_profile=True,
            user__is_active=True,
            district__is_active=True,
        )
        .select_related("user", "district")
        .order_by("district_id", "-created_at", "-pk")
    )
    newest_officers = {}
    for profile in active_officers:
        newest_officers.setdefault(profile.district_id, profile)

    for district_id, profile in newest_officers.items():
        shared_assignments = DistrictAssignment.objects.filter(
            district_id=district_id,
            record__district_id=district_id,
            is_current=True,
        ).exclude(officer=profile.user)
        shared_count = shared_assignments.values("record_id").distinct().count()
        if not shared_count:
            continue

        marker_message = (
            f"Existing records for {profile.district.district_name} "
            f"(district {district_id}) are available "
            "on your dashboard; current assignments were not changed."
        )
        _, created = Notification.objects.get_or_create(
            user=profile.user,
            message=marker_message,
        )
        if not created:
            continue

        results["shared"] += shared_count
        results["shared_users"] += 1
        notification = officer_notifications.get(profile.user_id)
        if notification is None:
            notification = {
                "user": profile.user,
                "district_name": profile.district.district_name,
                "mapped_count": 0,
                "shared_count": 0,
                "email": profile.email or profile.user.email,
            }
            officer_notifications[profile.user_id] = notification
        notification["shared_count"] += shared_count

    for notification in officer_notifications.values():
        officer = notification["user"]
        if notification["mapped_count"]:
            Notification.objects.create(
                user=officer,
                message=(
                    f"Mapping complete: {notification['mapped_count']} existing record(s) "
                    f"are available on your {notification['district_name']} dashboard."
                ),
            )
        email = notification["email"]
        if email:
            transaction.on_commit(
                lambda email=email, notification=notification: (
                    _send_district_mapping_email(
                        email,
                        notification["district_name"],
                        notification["mapped_count"],
                        notification["shared_count"],
                    )
                )
            )
        else:
            logger.info(
                "District officer %s has no email address; in-app notification was created.",
                officer.pk,
            )

    return results


@transaction.atomic
def import_pin_code_frame(frame, source_filename):
    if frame.empty:
        raise ValueError("The Excel file contains no data rows.")

    columns = {normalize(column): column for column in frame.columns}
    aliases = {
        "state": ("state", "state name"),
        "district": ("district", "district name"),
        "pin code": ("pin code", "pincode", "pin"),
    }
    mapping = {}
    for field, names in aliases.items():
        for name in names:
            if normalize(name) in columns:
                mapping[field] = columns[normalize(name)]
                break

    missing = [field.title() for field in aliases if field not in mapping]
    if missing:
        raise ValueError("Missing required columns: " + ", ".join(missing))

    def cell_text(value):
        return "" if pd.isna(value) else str(value).strip()

    imported = 0
    updated = 0
    rejected = []
    source = f"Excel upload: {source_filename}"[:120]

    for index, row in frame.iterrows():
        state_name = cell_text(row[mapping["state"]])
        district_name = cell_text(row[mapping["district"]])
        pin_code = cell_text(row[mapping["pin code"]])
        if not state_name and not district_name and not pin_code:
            continue

        row_number = index + 2
        if not state_name or not district_name or not pin_code:
            rejected.append((row_number, "State, District, and Pincode are all required."))
            continue
        if len(state_name) > 120 or len(district_name) > 120:
            rejected.append((row_number, "State and District names must be at most 120 characters."))
            continue
        if not re.fullmatch(r"\d{6}", pin_code):
            rejected.append((row_number, "Pincode must contain exactly six digits."))
            continue

        district = District.objects.filter(
            district_name__iexact=district_name,
            state_name__iexact=state_name,
        ).first()
        if district is None:
            district = District.objects.create(
                district_name=district_name,
                state_name=state_name,
            )

        existing_mappings = PinCode.objects.filter(
            district=district,
            pin_code=pin_code,
        )
        if existing_mappings.exists():
            existing_mappings.update(
                source=source,
                verification_status="VERIFIED",
            )
            updated += 1
        else:
            PinCode.objects.create(
                pin_code=pin_code,
                post_office_name="",
                district=district,
                source=source,
                verification_status="VERIFIED",
            )
        imported += 1

    return {"imported": imported, "updated": updated, "rejected": rejected}
