from django import forms
from django.db.models import Q

from apps.tickets.models import Ticket


class TicketCreateForm(forms.ModelForm):
    class Meta:
        model = Ticket
        fields = ["title", "description", "ticket_type", "priority", "product",
                  "assignees", "deadline"]
        widgets = {
            "title": forms.TextInput(attrs={
                "class": "form-input",
                "placeholder": "Brief summary of the issue",
            }),
            "description": forms.Textarea(attrs={
                "class": "form-input",
                "rows": 5,
                "placeholder": "Detailed description...",
            }),
            "ticket_type": forms.Select(attrs={"class": "form-input"}),
            "priority": forms.Select(attrs={"class": "form-input"}),
            "product": forms.Select(attrs={"class": "form-input"}),
            "assignees": forms.SelectMultiple(attrs={
                "class": "form-input",
                "size": 6,
            }),
            "deadline": forms.DateTimeInput(attrs={
                "class": "form-input",
                "type": "datetime-local",
            }),
        }

    def __init__(self, *args, company=None, product=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if company:
            from django.contrib.auth import get_user_model
            from apps.products.access import accessible_products
            from apps.products.models import Product
            if user is not None:
                self.fields["product"].queryset = accessible_products(user, company)
            else:
                self.fields["product"].queryset = Product.objects.filter(company=company)
            if product:
                from apps.products.access import product_users
                self.fields["assignees"].queryset = product_users(product, company)
            else:
                self.fields["assignees"].queryset = (
                    get_user_model().objects.filter(memberships__company=company).order_by("username")
                )
        else:
            self.fields["product"].queryset = Ticket._meta.get_field("product").remote_field.model.objects.none()
            self.fields["assignees"].queryset = (
                Ticket._meta.get_field("assignees").remote_field.model.objects.none()
            )


class TicketEditForm(forms.ModelForm):
    class Meta:
        model = Ticket
        fields = ["title", "description", "ticket_type", "priority", "status",
                  "assignees", "deadline"]
        widgets = {
            "title": forms.TextInput(attrs={"class": "form-input"}),
            "description": forms.Textarea(attrs={"class": "form-input", "rows": 5}),
            "ticket_type": forms.Select(attrs={"class": "form-input"}),
            "priority": forms.Select(attrs={"class": "form-input"}),
            "status": forms.Select(attrs={"class": "form-input"}),
            "assignees": forms.SelectMultiple(attrs={
                "class": "form-input",
                "size": 6,
            }),
            "deadline": forms.DateTimeInput(attrs={
                "class": "form-input",
                "type": "datetime-local",
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Only this company's people, plus whoever is already on the ticket. Without this the field
        # offered, and accepted, every account on the whole install.
        from django.contrib.auth import get_user_model
        users = get_user_model().objects
        members = users.filter(memberships__company_id=self.instance.company_id).values("pk")
        current = self.instance.assignees.values("pk") if self.instance.pk else []
        self.fields["assignees"].queryset = users.filter(Q(pk__in=members) | Q(pk__in=current)).order_by("username")


class TicketDeadlineForm(forms.ModelForm):
    class Meta:
        model = Ticket
        fields = ["deadline"]
        widgets = {
            "deadline": forms.DateTimeInput(attrs={
                "class": "form-input",
                "type": "datetime-local",
            }),
        }


class TicketCommentForm(forms.Form):
    body = forms.CharField(
        widget=forms.Textarea(attrs={
            "class": "form-input",
            "rows": 3,
            "placeholder": "Add a comment...",
        }),
    )


def error_summary(form):
    """One readable line naming every field that failed, for the error toast."""
    parts = []
    for name, errs in form.errors.items():
        label = "Form" if name == "__all__" else form.fields[name].label or name.replace("_", " ").capitalize()
        parts.append(f"{label}: {errs[0]}")
    return "Could not save. " + " ".join(parts)
