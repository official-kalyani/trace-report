from django.conf import settings
from django.db import models
from django.utils import timezone

class UserProfile(models.Model):
    ROLE_CHOICES=[
        ("ADMIN","Administrator"),
        ("DISTRICT","District"),
        ("POLICE_STATION","Police Station"),
        ("VIEWER","Viewer"),
    ]
    user=models.OneToOneField(settings.AUTH_USER_MODEL,on_delete=models.CASCADE,related_name="profile")
    role=models.CharField("category",max_length=30,choices=ROLE_CHOICES,default="VIEWER")
    full_name=models.CharField(max_length=150)
    phone=models.CharField(max_length=30,blank=True)
    email=models.EmailField("email ID",blank=True,default="")
    district=models.ForeignKey("District",null=True,blank=True,on_delete=models.SET_NULL,related_name="profiles")
    police_station=models.ForeignKey("PoliceStation",null=True,blank=True,on_delete=models.SET_NULL,related_name="profiles")
    is_active_profile=models.BooleanField(default=True)
    created_at=models.DateTimeField(auto_now_add=True)
    updated_at=models.DateTimeField(auto_now=True)
    def __str__(self): return self.full_name


class SecurityQuestionAnswer(models.Model):
    QUESTION_CHOICES = [
        ("FIRST_SCHOOL", "What was the name of your first school?"),
        ("FIRST_PET", "What was the name of your first pet?"),
        ("BIRTH_CITY", "In which city were you born?"),
        ("CHILDHOOD_FRIEND", "What is the name of your childhood best friend?"),
        ("FAVORITE_TEACHER", "What was your favorite teacher's name?"),
    ]
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="security_answer",
    )
    question = models.CharField(max_length=30, choices=QUESTION_CHOICES)
    answer_hash = models.CharField(max_length=128)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user} - {self.get_question_display()}"


class AccountLockout(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="account_lockout",
    )
    failed_attempts = models.PositiveSmallIntegerField(default=0)
    is_locked = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user} ({'locked' if self.is_locked else 'unlocked'})"

class District(models.Model):
    district_name=models.CharField(max_length=120)
    state_name=models.CharField(max_length=120)
    is_active=models.BooleanField(default=True)
    class Meta: unique_together=("district_name","state_name")
    def __str__(self): return f"{self.district_name}, {self.state_name}"

class PoliceStation(models.Model):
    station_name=models.CharField(max_length=150)
    district=models.ForeignKey(District,on_delete=models.CASCADE,related_name="police_stations")
    is_active=models.BooleanField(default=True)
    class Meta: unique_together=("station_name","district")
    def __str__(self): return f"{self.station_name} - {self.district}"

class PinCode(models.Model):
    pin_code=models.CharField(max_length=6,db_index=True)
    post_office_name=models.CharField(max_length=160,blank=True)
    district=models.ForeignKey(District,on_delete=models.CASCADE,related_name="pin_codes")
    source=models.CharField(max_length=120,default="SYNTHETIC DEMO DATA")
    verification_status=models.CharField(max_length=20,default="UNVERIFIED")
    class Meta: unique_together=("pin_code","post_office_name","district")
    def __str__(self): return f"{self.pin_code} - {self.post_office_name}"

class ImportBatch(models.Model):
    file=models.FileField(upload_to="uploads/%Y/%m/")
    original_filename=models.CharField(max_length=255)
    content_sha256=models.CharField(max_length=64,null=True,blank=True,unique=True)
    uploaded_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.SET_NULL,null=True)
    total_rows=models.PositiveIntegerField(default=0)
    imported_rows=models.PositiveIntegerField(default=0)
    rejected_rows=models.PositiveIntegerField(default=0)
    created_at=models.DateTimeField(auto_now_add=True)

class MobileTheftRecord(models.Model):
    RECOVERY=[("NOT_RECOVERED","Not Recovered"),("UNDER_INVESTIGATION","Under Investigation"),("RECOVERED","Recovered"),("HANDED_OVER","Handed Over"),("CLOSED","Closed")]
    request_id=models.CharField(max_length=80,db_index=True)
    reporting_number=models.CharField(max_length=100,blank=True)
    imei=models.CharField(max_length=32,blank=True,db_index=True)
    imei_valid=models.BooleanField(default=False)
    brand=models.CharField(max_length=100,blank=True)
    model=models.CharField(max_length=120,blank=True)
    number_used_after_lost=models.CharField(max_length=30,blank=True)
    alternate_number=models.CharField(max_length=30,blank=True)
    latest_access_after_lost=models.DateTimeField(null=True,blank=True)
    complainant_name=models.CharField(max_length=180,blank=True)
    address=models.TextField(blank=True)
    pin_code=models.CharField(max_length=6,blank=True,db_index=True)
    district=models.ForeignKey(District,null=True,blank=True,on_delete=models.SET_NULL,related_name="records")
    police_station=models.ForeignKey("PoliceStation",null=True,blank=True,on_delete=models.SET_NULL,related_name="records")
    state_name=models.CharField(max_length=120,blank=True)
    recovery_status=models.CharField(max_length=30,choices=RECOVERY,default="NOT_RECOVERED")
    recovery_date=models.DateField(null=True,blank=True)
    recovery_remarks=models.TextField(blank=True)
    import_batch=models.ForeignKey(ImportBatch,null=True,blank=True,on_delete=models.SET_NULL)
    created_at=models.DateTimeField(auto_now_add=True)
    updated_at=models.DateTimeField(auto_now=True)
    def __str__(self): return f"{self.request_id} / {self.imei}"

class ImportError(models.Model):
    batch=models.ForeignKey(ImportBatch,on_delete=models.CASCADE,related_name="errors")
    row_number=models.PositiveIntegerField()
    request_id=models.CharField(max_length=80,blank=True)
    reason=models.TextField()
    raw_data=models.JSONField(default=dict,blank=True)
    created_at=models.DateTimeField(auto_now_add=True)

class DistrictAssignment(models.Model):
    ACK=[("PENDING","Pending"),("ACKNOWLEDGED","Acknowledged")]
    record=models.ForeignKey(MobileTheftRecord,on_delete=models.CASCADE,related_name="assignments")
    officer=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.PROTECT,related_name="district_assignments")
    district=models.ForeignKey(District,on_delete=models.CASCADE)
    assigned_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.SET_NULL,null=True,related_name="assignments_created")
    assigned_at=models.DateTimeField(default=timezone.now)
    acknowledgement_status=models.CharField(max_length=20,choices=ACK,default="PENDING")
    acknowledged_at=models.DateTimeField(null=True,blank=True)
    recovery_status_at_forwarding=models.CharField(max_length=30)
    officer_remarks=models.TextField(blank=True)
    is_current=models.BooleanField(default=True)
    class Meta: indexes=[models.Index(fields=["officer","is_current"])]
    def __str__(self): return f"{self.record.request_id} -> {self.officer}"

class RecoveryHistory(models.Model):
    record=models.ForeignKey(MobileTheftRecord,on_delete=models.CASCADE,related_name="recovery_history")
    assignment=models.ForeignKey(DistrictAssignment,null=True,blank=True,on_delete=models.SET_NULL)
    old_status=models.CharField(max_length=30,blank=True)
    new_status=models.CharField(max_length=30)
    recovery_date=models.DateField(null=True,blank=True)
    location=models.CharField(max_length=255,blank=True)
    remarks=models.TextField(blank=True)
    updated_by=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.SET_NULL,null=True)
    created_at=models.DateTimeField(auto_now_add=True)

class Notification(models.Model):
    user=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.CASCADE,related_name="cyber_notifications")
    message=models.CharField(max_length=255)
    is_read=models.BooleanField(default=False)
    created_at=models.DateTimeField(auto_now_add=True)

class Announcement(models.Model):
    title = models.CharField(max_length=150)
    message = models.TextField()
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at", "-pk")

    def __str__(self):
        return self.title

class AuditLog(models.Model):
    user=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.SET_NULL,null=True)
    action=models.CharField(max_length=100)
    object_reference=models.CharField(max_length=120,blank=True)
    details=models.TextField(blank=True)
    ip_address=models.GenericIPAddressField(null=True,blank=True)
    created_at=models.DateTimeField(auto_now_add=True)
