from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordResetForm, SetPasswordForm
from django.contrib.auth.hashers import check_password, make_password
from django.db.models import Q

from .models import MobileTheftRecord, SecurityQuestionAnswer


TAILWIND_INPUT_CLASSES = (
    "w-full rounded-xl border border-slate-300 bg-white px-4 py-3 "
    "text-sm text-slate-900 shadow-sm outline-none transition "
    "focus:border-blue-600 focus:ring-4 focus:ring-blue-100"
)
MAX_UPLOAD_SIZE = 50 * 1024 * 1024


class SecurityPasswordChangeForm(SetPasswordForm):
    security_question = forms.ChoiceField(
        label="Security question",
        choices=SecurityQuestionAnswer.QUESTION_CHOICES,
        widget=forms.Select(
            attrs={"class": "form-select security-question"}
        ),
    )
    security_answer = forms.CharField(
        label="Security answer",
        max_length=150,
        widget=forms.TextInput(
            attrs={
                "autocomplete": "off",
                "class": "security-answer",
                "placeholder": "Enter your answer",
            }
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        field_classes = (
            "w-full rounded-xl border border-slate-300 bg-white px-4 py-3 "
            "text-sm text-slate-900 shadow-sm outline-none transition "
            "focus:border-blue-600 focus:ring-4 focus:ring-blue-100"
        )
        self.fields["security_question"].widget.attrs.update(
            {"class": field_classes}
        )
        self.fields["security_answer"].widget.attrs.update(
            {"class": field_classes}
        )
        self.fields["new_password1"].widget.attrs.update(
            {"class": field_classes}
        )
        self.fields["new_password2"].widget.attrs.update(
            {"class": field_classes}
        )
        self.security_record = SecurityQuestionAnswer.objects.filter(
            user=self.user
        ).first()
        if self.security_record:
            self.fields["security_question"].initial = self.security_record.question
            self.fields["security_answer"].help_text = (
                "Enter the answer you saved for your selected security question."
            )
        else:
            self.fields["security_answer"].help_text = (
                "Choose a question and save an answer for future password changes."
            )
        self.order_fields(
            ["security_question", "security_answer", "new_password1", "new_password2"]
        )

    def clean(self):
        cleaned_data = super().clean()
        question = cleaned_data.get("security_question")
        answer = cleaned_data.get("security_answer", "").strip()
        if not question or not answer:
            return cleaned_data

        if self.security_record:
            if self.security_record.question != question:
                self.add_error(
                    "security_question",
                    "Select the security question you configured previously.",
                )
            elif not check_password(
                answer.casefold(), self.security_record.answer_hash
            ):
                self.add_error("security_answer", "The security answer is incorrect.")
        return cleaned_data

    def save(self, commit=True):
        user = super().save(commit=commit)
        if commit:
            answer = self.cleaned_data["security_answer"].strip().casefold()
            SecurityQuestionAnswer.objects.update_or_create(
                user=user,
                defaults={
                    "question": self.cleaned_data["security_question"],
                    "answer_hash": make_password(answer),
                },
            )
        return user


class ProfileEmailPasswordResetForm(PasswordResetForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["email"].widget.attrs.update({"class": TAILWIND_INPUT_CLASSES})

    def get_users(self, email):
        users = get_user_model()._default_manager.filter(
            Q(email__iexact=email) | Q(profile__email__iexact=email),
            is_active=True,
            is_superuser=True,
        ).distinct()
        for user in users:
            if not user.has_usable_password():
                continue
            if user.email.casefold() != email.casefold():
                user.email = email
            yield user


class DistrictPinCodeUploadForm(forms.Form):
    file = forms.FileField(
        label="PIN code Excel file",
        help_text="Upload an XLSX or XLS file. Store PIN codes as text to preserve leading zeroes.",
        widget=forms.FileInput(
            attrs={"accept": ".xlsx,.xls", "class": TAILWIND_INPUT_CLASSES}
        ),
    )

    def clean_file(self):
        uploaded_file = self.cleaned_data["file"]
        if not uploaded_file.name.lower().endswith((".xlsx", ".xls")):
            raise forms.ValidationError("Upload an XLSX or XLS file.")
        if uploaded_file.size > MAX_UPLOAD_SIZE:
            raise forms.ValidationError("Maximum file size is 50 MB.")
        return uploaded_file


class ConfirmDeleteAllRecordsForm(forms.Form):
    confirmation = forms.CharField(
        label='Type "DELETE ALL" to confirm',
        max_length=10,
        widget=forms.TextInput(
            attrs={"autocomplete": "off", "class": TAILWIND_INPUT_CLASSES}
        ),
    )

    def clean_confirmation(self):
        confirmation = self.cleaned_data["confirmation"].strip()
        if confirmation != "DELETE ALL":
            raise forms.ValidationError('Enter "DELETE ALL" exactly to continue.')
        return confirmation


class ExcelUploadForm(forms.Form):
    file = forms.FileField(
        widget=forms.FileInput(attrs={"class": TAILWIND_INPUT_CLASSES})
    )

    def clean_file(self):
        f=self.cleaned_data["file"]
        if not f.name.lower().endswith((".xlsx",".xls",".csv")): raise forms.ValidationError("Upload XLSX, XLS or CSV only.")
        if f.size > MAX_UPLOAD_SIZE: raise forms.ValidationError("Maximum file size is 50 MB.")
        return f


class RecoveryUpdateForm(forms.Form):
    status = forms.ChoiceField(
        choices=MobileTheftRecord.RECOVERY,
        widget=forms.Select(attrs={"class": TAILWIND_INPUT_CLASSES}),
    )
    recovery_date = forms.DateField(
        required=False,
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(
            attrs={"type": "date", "class": TAILWIND_INPUT_CLASSES}
        ),
    )
    remarks = forms.CharField(
        required=False,
        max_length=4000,
        widget=forms.TextInput(attrs={"class": TAILWIND_INPUT_CLASSES}),
    )


class RecoveryReportForm(forms.Form):
    recovery_date = forms.DateField(
        required=False,
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(
            attrs={"type": "date", "class": TAILWIND_INPUT_CLASSES}
        ),
        help_text="Leave blank to use today's date.",
    )
    remarks = forms.CharField(
        required=False,
        max_length=4000,
        widget=forms.Textarea(
            attrs={"rows": 3, "class": TAILWIND_INPUT_CLASSES}
        ),
    )


class TailwindSetPasswordForm(SetPasswordForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["new_password1"].widget.attrs.update(
            {"class": TAILWIND_INPUT_CLASSES}
        )
        self.fields["new_password2"].widget.attrs.update(
            {"class": TAILWIND_INPUT_CLASSES}
        )
