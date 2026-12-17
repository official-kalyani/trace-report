from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.generics import ListAPIView, RetrieveAPIView
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from rest_framework_simplejwt.views import TokenObtainPairView

from .models import (
    AccountLockout,
    MobileTheftRecord,
    RecoveryHistory,
    UserProfile,
)
from .views import (
    _find_login_user,
    _record_failed_login,
    records_for_user,
    role_for_user,
    write_audit_log,
)


class ProjectTokenObtainPairSerializer(TokenObtainPairSerializer):
    def validate(self, attrs):
        user_model = get_user_model()
        username = attrs.get(user_model.USERNAME_FIELD)
        login_user = _find_login_user(username)
        lockout = (
            AccountLockout.objects.filter(user=login_user).first()
            if login_user is not None
            else None
        )
        if lockout and lockout.is_locked:
            raise AuthenticationFailed(
                "This account is locked after five failed sign-in attempts."
            )

        try:
            data = super().validate(attrs)
        except AuthenticationFailed:
            if login_user is not None and _record_failed_login(login_user):
                raise AuthenticationFailed(
                    "This account is locked after five failed sign-in attempts."
                )
            raise

        if role_for_user(self.user) is None:
            raise AuthenticationFailed("This account has no active application profile.")
        AccountLockout.objects.filter(user=self.user).update(failed_attempts=0)
        return data


class ProjectTokenObtainPairView(TokenObtainPairView):
    serializer_class = ProjectTokenObtainPairSerializer


class RecoveryHistorySerializer(serializers.ModelSerializer):
    updated_by = serializers.SerializerMethodField()

    class Meta:
        model = RecoveryHistory
        fields = (
            "old_status",
            "new_status",
            "recovery_date",
            "location",
            "remarks",
            "updated_by",
            "created_at",
        )

    def get_updated_by(self, history):
        return history.updated_by.get_username() if history.updated_by_id else None


class MobileTheftRecordListSerializer(serializers.ModelSerializer):
    district_id = serializers.IntegerField(read_only=True, allow_null=True)
    district_name = serializers.SerializerMethodField()
    police_station_id = serializers.IntegerField(read_only=True, allow_null=True)
    police_station_name = serializers.SerializerMethodField()

    class Meta:
        model = MobileTheftRecord
        fields = (
            "id",
            "request_id",
            "imei",
            "imei_valid",
            "brand",
            "model",
            "pin_code",
            "district_id",
            "district_name",
            "police_station_id",
            "police_station_name",
            "state_name",
            "recovery_status",
            "recovery_date",
            "created_at",
            "updated_at",
        )

    def get_district_name(self, record):
        return record.district.district_name if record.district_id else None

    def get_police_station_name(self, record):
        return record.police_station.station_name if record.police_station_id else None


class MobileTheftRecordDetailSerializer(MobileTheftRecordListSerializer):
    recovery_history = RecoveryHistorySerializer(many=True, read_only=True)

    class Meta(MobileTheftRecordListSerializer.Meta):
        fields = MobileTheftRecordListSerializer.Meta.fields + (
            "reporting_number",
            "number_used_after_lost",
            "alternate_number",
            "latest_access_after_lost",
            "complainant_name",
            "address",
            "recovery_remarks",
            "recovery_history",
        )


class DistrictUserSerializer(serializers.ModelSerializer):
    user_id = serializers.IntegerField(read_only=True)
    username = serializers.CharField(source="user.username", read_only=True)
    district_id = serializers.IntegerField(read_only=True)
    district_name = serializers.CharField(source="district.district_name", read_only=True)

    class Meta:
        model = UserProfile
        fields = ("user_id", "username", "full_name", "district_id", "district_name")


class RecoveryReportAPISerializer(serializers.Serializer):
    recovery_date = serializers.DateField(required=False, allow_null=True)
    remarks = serializers.CharField(required=False, allow_blank=True, max_length=4000)


class RecordsQuerysetMixin:
    def get_record_user(self):
        return self.request.user

    def get_queryset(self):
        records = (
            records_for_user(self.get_record_user())
            .select_related("district", "police_station")
            .prefetch_related("recovery_history__updated_by")
        )
        search = self.request.query_params.get(
            "search",
            self.request.query_params.get("q", ""),
        ).strip()
        if search:
            records = records.filter(
                Q(request_id__icontains=search)
                | Q(imei__icontains=search)
                | Q(pin_code__icontains=search)
            )

        district_filter = self.request.query_params.get("district", "").strip()
        if district_filter == "mapped":
            records = records.filter(district__isnull=False)
        elif district_filter == "unmapped":
            records = records.filter(district__isnull=True)
        elif district_filter:
            if not district_filter.isdecimal():
                raise ValidationError(
                    {"district": "Use a district ID, 'mapped', or 'unmapped'."}
                )
            records = records.filter(district_id=int(district_filter))

        recovery_status = self.request.query_params.get("recovery_status", "").strip()
        valid_statuses = {value for value, _ in MobileTheftRecord.RECOVERY}
        if recovery_status:
            if recovery_status not in valid_statuses:
                raise ValidationError(
                    {"recovery_status": "Select a valid recovery status."}
                )
            records = records.filter(recovery_status=recovery_status)

        return records.order_by("-created_at", "-pk")


class RecordsListAPIView(RecordsQuerysetMixin, ListAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = MobileTheftRecordListSerializer


class RecordDetailAPIView(RecordsQuerysetMixin, RetrieveAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = MobileTheftRecordDetailSerializer


class IsSuperuser(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_superuser)


class DistrictUsersListAPIView(ListAPIView):
    permission_classes = (IsAuthenticated, IsSuperuser)
    serializer_class = DistrictUserSerializer

    def get_queryset(self):
        return (
            UserProfile.objects.filter(
                role="DISTRICT",
                is_active_profile=True,
                user__is_active=True,
                district__is_active=True,
            )
            .select_related("user", "district")
            .order_by("district__state_name", "district__district_name", "full_name", "user__username")
        )


class DistrictUserRecordsAPIView(RecordsQuerysetMixin, ListAPIView):
    permission_classes = (IsAuthenticated,)
    serializer_class = MobileTheftRecordListSerializer

    def get_record_user(self):
        user_id = self.kwargs["user_id"]
        if not self.request.user.is_superuser and self.request.user.pk != user_id:
            raise PermissionDenied("You can only view records for your own district account.")

        profile = get_object_or_404(
            UserProfile.objects.select_related("user"),
            user_id=user_id,
            role="DISTRICT",
            is_active_profile=True,
            user__is_active=True,
        )
        return profile.user


class RecordRecoveryAPIView(APIView):
    permission_classes = (IsAuthenticated,)
    allowed_roles = {"ADMIN", "DISTRICT", "POLICE_STATION"}

    def post(self, request, pk):
        if role_for_user(request.user) not in self.allowed_roles:
            raise PermissionDenied("Your account is not permitted to report recovery.")

        report = RecoveryReportAPISerializer(data=request.data)
        report.is_valid(raise_exception=True)

        with transaction.atomic():
            record = get_object_or_404(
                records_for_user(request.user).select_for_update(),
                pk=pk,
            )
            if record.recovery_status == "RECOVERED":
                return Response(
                    {"detail": "This record is already marked as recovered."},
                    status=status.HTTP_409_CONFLICT,
                )

            old_status = record.recovery_status
            record.recovery_status = "RECOVERED"
            record.recovery_date = (
                report.validated_data.get("recovery_date") or timezone.localdate()
            )
            record.recovery_remarks = report.validated_data.get("remarks", "")
            record.save(
                update_fields=(
                    "recovery_status",
                    "recovery_date",
                    "recovery_remarks",
                    "updated_at",
                )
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

        return Response(
            MobileTheftRecordDetailSerializer(record).data,
            status=status.HTTP_200_OK,
        )
