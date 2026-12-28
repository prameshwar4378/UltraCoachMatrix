from django import forms

from .models import InstituteEmailConfig, InstituteSmsConfig, WhatsAppInstituteSession, WhatsAppMessageTemplate


class WhatsAppSettingsForm(forms.ModelForm):
    class Meta:
        model = WhatsAppInstituteSession
        fields = [
            "is_enabled",
            "send_mode_admission",
            "send_mode_fee_received",
            "send_mode_birthday",
            "birthday_send_time",
            "birthday_daily_cap",
            "recipient_priority",
            "default_country_code",
        ]
        widgets = {
            "is_enabled": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "send_mode_admission": forms.Select(attrs={"class": "form-select"}),
            "send_mode_fee_received": forms.Select(attrs={"class": "form-select"}),
            "send_mode_birthday": forms.Select(attrs={"class": "form-select"}),
            "birthday_send_time": forms.TimeInput(
                attrs={"class": "form-control", "type": "time"},
                format="%H:%M",
            ),
            "birthday_daily_cap": forms.NumberInput(
                attrs={"class": "form-control", "min": "1", "max": "500"}
            ),
            "recipient_priority": forms.Select(attrs={"class": "form-select"}),
            "default_country_code": forms.TextInput(attrs={"class": "form-control", "placeholder": "91", "maxlength": "6"}),
        }
        labels = {
            "is_enabled": "Enable WhatsApp Bridge for this Institute",
            "send_mode_admission": "Student Admission Message Mode",
            "send_mode_fee_received": "Fee Payment Received Message Mode",
            "send_mode_birthday": "Birthday Wish Mode",
            "birthday_send_time": "Start Time",
            "birthday_daily_cap": "Daily Cap",
            "recipient_priority": "Default Parent Recipient",
            "default_country_code": "Country Code",
        }


class WhatsAppTemplateForm(forms.ModelForm):
    class Meta:
        model = WhatsAppMessageTemplate
        fields = ["name", "purpose", "body", "is_default", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. Admission Welcome - English"}),
            "purpose": forms.Select(attrs={"class": "form-select", "id": "waTemplatePurpose"}),
            "body": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 7,
                    "id": "waTemplateBody",
                    "placeholder": "Write your WhatsApp message using {{student_name}}, {{admission_number}}, etc.",
                }
            ),
            "is_default": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "is_active": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }
        labels = {
            "is_default": "Use as default template for this purpose",
            "is_active": "Active template",
        }


class ManualWhatsAppMessageForm(forms.Form):
    phone = forms.CharField(
        max_length=32,
        required=True,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. 9876543210"}),
        label="Recipient Phone Number",
    )
    recipient_name = forms.CharField(
        max_length=160,
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Parent / Recipient name (optional)"}),
        label="Recipient Name",
    )
    purpose = forms.ChoiceField(
        choices=WhatsAppMessageTemplate.Purpose.choices,
        initial=WhatsAppMessageTemplate.Purpose.CUSTOM,
        widget=forms.Select(attrs={"class": "form-select"}),
        label="Purpose",
    )
    message = forms.CharField(
        required=True,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 5, "placeholder": "Type your message..."}),
        label="Message Text",
    )


class InstituteEmailConfigForm(forms.ModelForm):
    smtp_password = forms.CharField(
        required=False,
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "placeholder": "Leave blank to keep saved password", "autocomplete": "new-password"},
            render_value=False,
        ),
        label="SMTP / App Password",
    )

    class Meta:
        model = InstituteEmailConfig
        fields = [
            "is_enabled",
            "sender_name",
            "from_email",
            "reply_to_email",
            "smtp_host",
            "smtp_port",
            "use_tls",
            "use_ssl",
            "smtp_username",
            "smtp_password",
            "send_student_welcome",
            "send_payment_receipt",
        ]
        widgets = {
            "is_enabled": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "sender_name": forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. Bright Future Academy"}),
            "from_email": forms.EmailInput(attrs={"class": "form-control", "placeholder": "noreply@yourschool.com"}),
            "reply_to_email": forms.EmailInput(attrs={"class": "form-control", "placeholder": "office@yourschool.com"}),
            "smtp_host": forms.TextInput(attrs={"class": "form-control", "placeholder": "smtp.gmail.com"}),
            "smtp_port": forms.NumberInput(attrs={"class": "form-control", "placeholder": "587", "min": "1", "max": "65535"}),
            "use_tls": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "use_ssl": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "smtp_username": forms.TextInput(attrs={"class": "form-control", "placeholder": "your-email@gmail.com", "autocomplete": "off"}),
            "send_student_welcome": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "send_payment_receipt": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }
        labels = {
            "is_enabled": "Enable Custom Email (SMTP)",
            "sender_name": "Sender Name",
            "from_email": "From Email",
            "reply_to_email": "Reply-To Email",
            "smtp_host": "SMTP Host",
            "smtp_port": "SMTP Port",
            "use_tls": "Use TLS (Port 587)",
            "use_ssl": "Use SSL (Port 465)",
            "smtp_username": "SMTP Username",
            "send_student_welcome": "Student Admission Welcome Email",
            "send_payment_receipt": "Fee Payment Receipt Email",
        }

    def save(self, commit=True):
        instance = super().save(commit=False)
        new_password = self.cleaned_data.get("smtp_password") or ""
        if not new_password and self.instance.pk:
            # Preserve existing stored password when left blank
            existing = InstituteEmailConfig.objects.filter(pk=self.instance.pk).values_list("smtp_password", flat=True).first() or ""
            instance.smtp_password = existing
        if commit:
            instance.save()
        return instance


class InstituteSmsConfigForm(forms.ModelForm):
    api_key = forms.CharField(
        required=False,
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "placeholder": "Leave blank to keep saved key", "autocomplete": "new-password"},
            render_value=False,
        ),
        label="API Key / Account SID",
    )
    api_secret = forms.CharField(
        required=False,
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "placeholder": "Leave blank to keep saved secret", "autocomplete": "new-password"},
            render_value=False,
        ),
        label="API Secret / Auth Token (Optional)",
    )

    class Meta:
        model = InstituteSmsConfig
        fields = [
            "is_enabled",
            "provider",
            "sender_id",
            "dlt_entity_id",
            "api_url",
            "api_key",
            "api_secret",
            "default_country_code",
            "send_mode_admission",
            "send_mode_fee_received",
            "dlt_template_admission",
            "dlt_template_fee_received",
        ]
        widgets = {
            "is_enabled": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "provider": forms.Select(attrs={"class": "form-select"}),
            "sender_id": forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. UCMEDU", "maxlength": "20"}),
            "dlt_entity_id": forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. 1201159000000000000"}),
            "api_url": forms.URLInput(attrs={"class": "form-control", "placeholder": "https://api.example.com/sms/send"}),
            "default_country_code": forms.TextInput(attrs={"class": "form-control", "placeholder": "91", "maxlength": "6"}),
            "send_mode_admission": forms.Select(attrs={"class": "form-select"}),
            "send_mode_fee_received": forms.Select(attrs={"class": "form-select"}),
            "dlt_template_admission": forms.TextInput(attrs={"class": "form-control", "placeholder": "Approved DLT Template ID"}),
            "dlt_template_fee_received": forms.TextInput(attrs={"class": "form-control", "placeholder": "Approved DLT Template ID"}),
        }
        labels = {
            "is_enabled": "Enable Text SMS Notifications",
            "provider": "SMS Provider",
            "sender_id": "Sender ID / Header",
            "dlt_entity_id": "DLT Entity ID",
            "api_url": "Gateway Endpoint URL",
            "default_country_code": "Country Code",
            "send_mode_admission": "Student Admission Mode",
            "send_mode_fee_received": "Fee Payment Received Mode",
            "dlt_template_admission": "Admission DLT Template ID",
            "dlt_template_fee_received": "Fee Receipt DLT Template ID",
        }

    def save(self, commit=True):
        instance = super().save(commit=False)
        new_key = self.cleaned_data.get("api_key") or ""
        new_secret = self.cleaned_data.get("api_secret") or ""
        if self.instance.pk:
            current = InstituteSmsConfig.objects.filter(pk=self.instance.pk).values("api_key", "api_secret").first() or {}
            if not new_key:
                instance.api_key = current.get("api_key", "")
            if not new_secret:
                instance.api_secret = current.get("api_secret", "")
        if commit:
            instance.save()
        return instance


