from django import forms
from django.contrib.auth import get_user_model

from apps.accounts.models import Membership
from apps.automation.models import MAX_WINDOW_MINUTES, AutoTicketRule
from apps.products.access import accessible_products


class AutoTicketRuleForm(forms.ModelForm):
    class Meta:
        model = AutoTicketRule
        fields = [
            "name", "product", "trigger_type", "severity",
            "threshold_count", "window_minutes", "action", "assign_to", "is_active",
        ]
        widgets = {
            "name": forms.TextInput(attrs={
                "class": "form-input",
                "placeholder": "High error rate on production",
            }),
            "product": forms.Select(attrs={"class": "form-input"}),
            "trigger_type": forms.Select(attrs={"class": "form-input"}),
            "severity": forms.Select(attrs={"class": "form-input"}),
            "threshold_count": forms.NumberInput(attrs={"class": "form-input", "min": 1}),
            "window_minutes": forms.NumberInput(attrs={"class": "form-input", "min": 1}),
            "action": forms.Select(attrs={"class": "form-input"}),
            "assign_to": forms.Select(attrs={"class": "form-input"}),
        }

    def __init__(self, *args, company, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].queryset = accessible_products(user, company)
        if not Membership.objects.filter(user=user, company=company, role__in=("owner", "admin")).exists():
            # A rule with no product acts on every product.
            self.fields["product"].required = True
            self.fields["product"].error_messages["required"] = "Choose a product."
        self.fields["assign_to"].queryset = get_user_model().objects.filter(memberships__company=company)

    def clean_window_minutes(self):
        minutes = self.cleaned_data["window_minutes"]
        if not 1 <= minutes <= MAX_WINDOW_MINUTES:
            raise forms.ValidationError(f"Use 1 to {MAX_WINDOW_MINUTES} minutes (one year).")
        return minutes
