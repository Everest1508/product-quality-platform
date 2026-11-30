from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import ValidationError
from django.utils.text import slugify

from apps.accounts.models import Company, Membership

User = get_user_model()


class SignupForm(UserCreationForm):
    email = forms.EmailField(required=True, widget=forms.EmailInput(attrs={
        "class": "form-input",
        "placeholder": "you@company.com",
    }))
    first_name = forms.CharField(max_length=150, required=True, widget=forms.TextInput(attrs={
        "class": "form-input",
        "placeholder": "First name",
    }))
    last_name = forms.CharField(max_length=150, required=True, widget=forms.TextInput(attrs={
        "class": "form-input",
        "placeholder": "Last name",
    }))

    class Meta:
        model = User
        fields = ("username", "email", "first_name", "last_name", "password1", "password2")
        widgets = {
            "username": forms.TextInput(attrs={
                "class": "form-input",
                "placeholder": "Username",
            }),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["password1"].widget.attrs.update({
            "class": "form-input",
            "placeholder": "Password",
        })
        self.fields["password2"].widget.attrs.update({
            "class": "form-input",
            "placeholder": "Confirm password",
        })


class LoginForm(forms.Form):
    # `autocomplete` is not cosmetic here. Without "username" the browser has
    # no idea which field is the account identifier, so it either offers nothing
    # or -- worse -- offers a *sign-up* credential on a sign-in form, and the
    # user then swears the password is right while the form is silently
    # submitting the wrong value. "current-password" likewise distinguishes
    # this from a saved sign-in for some other site.
    username = forms.CharField(widget=forms.TextInput(attrs={
        "class": "auth-input",
        "placeholder": "Username or email",
        "autofocus": True,
        "autocomplete": "username",
        "autocapitalize": "none",
        "autocorrect": "off",
        "spellcheck": "false",
    }))
    password = forms.CharField(widget=forms.PasswordInput(attrs={
        "class": "auth-input",
        "placeholder": "Password",
        "autocomplete": "current-password",
        # Flipped by the eye button in the surrounding .pw-wrap; inert where no
        # Alpine scope wraps the field.
        "x-bind:type": "show ? 'text' : 'password'",
    }))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Mirror the server's error state onto the input, so the red border and
        # the state a screen reader announces are the same decision. Writing
        # `aria-invalid` by hand in the template means two places to forget --
        # and a field that looks invalid to nobody but is announced as invalid
        # is worse than either alone.
        if not self.is_bound:
            return
        for name, errors in self.errors.items():
            if not errors:
                continue
            attrs = self.fields[name].widget.attrs
            attrs["aria-invalid"] = "true"
            if self.auto_id:
                # Matches the id the template prints on the .auth-err block.
                attrs["aria-describedby"] = f"{self.auto_id}_{name}-err"


class CompanyCreateForm(forms.ModelForm):
    class Meta:
        model = Company
        fields = ["name"]
        widgets = {
            "name": forms.TextInput(attrs={
                "class": "form-input",
                "placeholder": "Acme Corp",
            }),
        }

    def clean_name(self):
        name = self.cleaned_data["name"]
        slug = slugify(name)
        if not slug:
            raise ValidationError("Could not generate a valid slug from this name.")
        if Company.objects.filter(slug=slug).exists():
            raise ValidationError("A company with a similar name already exists.")
        return name

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.slug = slugify(instance.name)
        if commit:
            instance.save()
        return instance


class TeamCreateMemberForm(forms.Form):
    username = forms.CharField(max_length=150, widget=forms.TextInput(attrs={
        "class": "form-input",
        "placeholder": "Username",
    }))
    email = forms.EmailField(widget=forms.EmailInput(attrs={
        "class": "form-input",
        "placeholder": "teammate@company.com",
    }))
    first_name = forms.CharField(max_length=150, required=False, widget=forms.TextInput(attrs={
        "class": "form-input",
        "placeholder": "First name",
    }))
    last_name = forms.CharField(max_length=150, required=False, widget=forms.TextInput(attrs={
        "class": "form-input",
        "placeholder": "Last name",
    }))
    password = forms.CharField(widget=forms.PasswordInput(attrs={
        "class": "form-input",
        "placeholder": "Password",
    }))
    role = forms.ChoiceField(
        choices=[(r.value, r.label) for r in Membership.Role if r.value != "owner"],
        initial="developer",
        widget=forms.Select(attrs={"class": "form-input"}),
    )

    def __init__(self, *args, company=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.company = company

    def clean_username(self):
        username = self.cleaned_data["username"].strip()
        if User.objects.filter(username=username).exists():
            raise ValidationError("This username is already taken.")
        return username

    def clean_email(self):
        email = self.cleaned_data["email"].lower().strip()
        if User.objects.filter(email=email).exists():
            raise ValidationError("A user with this email already exists.")
        return email

    def save(self):
        user = User.objects.create_user(
            username=self.cleaned_data["username"],
            email=self.cleaned_data["email"],
            password=self.cleaned_data["password"],
            first_name=self.cleaned_data.get("first_name", ""),
            last_name=self.cleaned_data.get("last_name", ""),
        )
        return Membership.objects.create(
            user=user,
            company=self.company,
            role=self.cleaned_data["role"],
        )


class TeamEditForm(forms.Form):
    first_name = forms.CharField(max_length=150, required=False, widget=forms.TextInput(attrs={
        "class": "form-input",
        "placeholder": "First name",
    }))
    last_name = forms.CharField(max_length=150, required=False, widget=forms.TextInput(attrs={
        "class": "form-input",
        "placeholder": "Last name",
    }))
    email = forms.EmailField(widget=forms.EmailInput(attrs={
        "class": "form-input",
        "placeholder": "Email",
    }))
    discord_id = forms.CharField(max_length=64, required=False, widget=forms.TextInput(attrs={
        "class": "form-input",
        "placeholder": "e.g. 123456789012345678",
    }))
    role = forms.ChoiceField(
        choices=[(r.value, r.label) for r in Membership.Role if r.value != "owner"],
        widget=forms.Select(attrs={"class": "form-input"}),
    )
    is_leave_approver = forms.BooleanField(
        required=False,
        widget=forms.CheckboxInput(),
        label="Can approve leave",
    )
    late_exempt = forms.BooleanField(
        required=False,
        widget=forms.CheckboxInput(),
        label="Exempt from late marks",
    )

    def __init__(self, *args, membership=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.membership = membership
        self.fields["role"].initial = membership.role if membership else "developer"
        self.fields["is_leave_approver"].initial = (
            membership.is_leave_approver if membership else False
        )
        self.fields["late_exempt"].initial = membership.late_exempt if membership else False

    def clean_email(self):
        email = self.cleaned_data["email"].lower().strip()
        existing = User.objects.filter(email=email).exclude(pk=self.membership.user_id).exists()
        if existing:
            raise ValidationError("A user with this email already exists.")
        return email

    def save(self):
        user = self.membership.user
        user.first_name = self.cleaned_data.get("first_name", "")
        user.last_name = self.cleaned_data.get("last_name", "")
        user.email = self.cleaned_data["email"]
        user.discord_id = self.cleaned_data.get("discord_id", "")
        user.save(update_fields=["first_name", "last_name", "email", "discord_id"])
        new_role = self.cleaned_data["role"]
        if self.membership.role != new_role:
            self.membership.role = new_role
        self.membership.is_leave_approver = self.cleaned_data.get(
            "is_leave_approver", False
        )
        self.membership.late_exempt = self.cleaned_data.get("late_exempt", False)
        self.membership.save(update_fields=["role", "is_leave_approver", "late_exempt"])
        return self.membership


class ProfileForm(forms.ModelForm):
    def clean_email(self):
        email = self.cleaned_data["email"].strip()
        # Sign-in works by email, so taking someone else's address could lock them out. Only a change is checked:
        # accounts that already share an address can still edit everything else.
        if email and email.lower() != (self.instance.email or "").lower():
            if User.objects.filter(email__iexact=email).exclude(pk=self.instance.pk).exists():
                raise ValidationError("A user with this email already exists.")
        return email

    class Meta:
        model = User
        fields = ["first_name", "last_name", "email", "discord_id"]
        widgets = {
            "first_name": forms.TextInput(attrs={
                "class": "form-input",
            }),
            "last_name": forms.TextInput(attrs={
                "class": "form-input",
            }),
            "email": forms.EmailInput(attrs={
                "class": "form-input",
            }),
            "discord_id": forms.TextInput(attrs={
                "class": "form-input",
                "placeholder": "e.g. 123456789012345678",
            }),
        }
