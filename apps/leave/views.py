import datetime
from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Count
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from apps.attendance.models import weekly_off_for
from apps.core.redirects import safe_next
from apps.core.mixins import CompanyAdminRequiredMixin, CompanyMemberRequiredMixin
from apps.leave import service
from apps.leave.service import is_approver
from apps.leave.forms import LeaveDecisionForm, LeavePolicyForm, LeaveRequestForm
from apps.leave.models import LeavePolicy, LeaveRequest


class LeaveApproverRequiredMixin(CompanyMemberRequiredMixin):
    """Restrict a view to leave approvers, 403 otherwise.

    The check runs *before* the view, not after: deciding a request is a
    mutation, so a rejection that happened post-hoc would be too late.
    """

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and request.company and not is_approver(
            request.user, request.company
        ):
            return HttpResponseForbidden("Only leave approvers can do this.")
        return super().dispatch(request, *args, **kwargs)


def _report_errors(request, form):
    """Turn every form error into a toast.

    Both policy views redirect back to the list on failure, so a message is the
    only channel an error has -- and an error left out of it is an error the
    person who typed it never sees. The create view reported field errors and
    the update view did not, which meant a rejected paid spell cap was visible
    when adding a type and invisible when editing one.

    Labels come from the form rather than from `field.replace("_", " ")`, so the
    toast says "Paid days per spell" and not "max_consecutive_days".
    """
    labels = getattr(form, "fields", {})
    for field, errors in form.errors.items():
        if field == "__all__":
            for error in errors:
                messages.error(request, error)
            continue
        label = labels[field].label or field.replace("_", " ")
        for error in errors:
            messages.error(request, f"{label}: {error}")


def _request_context(request, extra=None):
    today = timezone.localdate()
    context = {
        "today": today,
        "can_approve": is_approver(request.user, request.company),
    }
    context.update(extra or {})
    return context


class MyLeaveView(CompanyMemberRequiredMixin, View):
    """Balances plus this employee's own request history."""

    template_name = "leave/my_leave.html"

    def get(self, request):
        year = service.selected_year(request.GET.get("year"))

        requests = (
            LeaveRequest.objects.filter(company=request.company, user=request.user)
            .select_related("policy", "decided_by")
            .order_by("-created_at")
        )

        context = _request_context(
            request,
            {
                "balances": service.balances_for(request.company, request.user, year),
                "requests": requests,
                "year": year,
                "year_label": str(year),
            },
        )
        return render(request, self.template_name, context)


class LeaveApplyView(CompanyMemberRequiredMixin, View):
    """Apply for leave. Everyone who is a company member may apply."""

    template_name = "leave/apply.html"

    def get(self, request):
        form = LeaveRequestForm(company=request.company, user=request.user)
        context = _request_context(
            request,
            {
                "form": form,
                "balances": service.balances_for(request.company, request.user),
            },
        )
        if request.headers.get("HX-Request") == "true":
            return render(request, "leave/partials/_apply_form.html", context)
        return render(request, self.template_name, context)

    def post(self, request):
        form = LeaveRequestForm(
            request.POST, company=request.company, user=request.user
        )
        context = _request_context(
            request,
            {
                "form": form,
                "balances": service.balances_for(request.company, request.user),
            },
        )
        if request.headers.get("HX-Request") == "true":
            if not form.is_valid():
                return render(request, "leave/partials/_apply_form.html", context, status=400)
            leave = form.save(request.user)
            service.announce_request(leave)
            context["form"] = LeaveRequestForm(company=request.company, user=request.user)
            return render(request, "leave/partials/_apply_form.html", context)

        if form.is_valid():
            leave = form.save(request.user)
            service.announce_request(leave)
            messages.success(request, "Leave request submitted for approval.")
            return redirect("leave:my_leave")

        return render(request, self.template_name, context)


class LeaveSplitPreviewView(CompanyMemberRequiredMixin, View):
    """What the posted dates would be charged as, before anything is saved.

    An applicant can no longer discover after submitting that their spell is half
    unpaid, so the apply screen has to show the split while they type. It is a
    preview, never a decision: nothing here is stored, and the numbers are
    recomputed on submit by the same `service.auto_split` that the preview used.

    Errors are rendered as an empty panel rather than as a 400. A half-typed
    range -- an end date before the start, or a weekend-only span -- is the
    normal state of the form while somebody is still filling it in, and
    decorating every keystroke with a validation error would be noise.
    """

    template_name = "leave/partials/_split_preview.html"

    def post(self, request):
        policy_id = request.POST.get("policy_id")
        start = request.POST.get("start_date")
        end = request.POST.get("end_date") or start
        half = bool(request.POST.get("is_half_day"))

        def panel(**kwargs):
            return render(request, self.template_name, kwargs)

        if not (policy_id and start):
            return panel()
        try:
            policy = LeavePolicy.objects.get(
                pk=policy_id, company=request.company
            )
        except (LeavePolicy.DoesNotExist, ValueError, TypeError):
            return panel()

        try:
            first, last = _parse_dates(start, end)
            if service.too_far(last):
                return panel()  # the form says why on submit
            days = Decimal("0.5") if half else service.working_days(
                first, last, weekly_off_for(request.company)
            )
        except ValidationError:
            return panel()
        if days <= 0:
            return panel()  # weekend-only span: nothing to price yet
        if first < timezone.localdate():
            return panel(past=True)  # the form refuses it on submit; say so now

        result = service.auto_split(
            request.company, request.user, policy, first, last, days
        )
        clash = service.clash_for(request.company, request.user, first, last)
        return panel(preview=result, policy=policy, days=days, clash=clash if clash["people"] else None,
                     clash_text=service.clash_sentence(clash))


def _parse_dates(start, end):
    """The two POSTed dates as `date` objects, or a ValidationError."""

    def one(value):
        try:
            return datetime.date.fromisoformat(value)
        except (TypeError, ValueError):
            raise ValidationError("Enter a date.")

    first = one(start)
    last = one(end)
    if last < first:
        raise ValidationError("End date is before the start date.")
    return first, last


class LeaveCancelView(CompanyMemberRequiredMixin, View):
    """Withdraw your own pending request."""

    def post(self, request, pk):
        leave = get_object_or_404(
            LeaveRequest, pk=pk, company=request.company, user=request.user
        )
        if not leave.is_pending:
            messages.error(request, "Only a pending request can be withdrawn.")
            return redirect("leave:my_leave")

        service.withdraw(leave, request.user)
        messages.success(request, "Leave request withdrawn.")
        return redirect("leave:my_leave")


class LeaveQueueView(LeaveApproverRequiredMixin, View):
    """Approvers: every pending request in the company."""

    template_name = "leave/approvals.html"

    def get(self, request):
        status = request.GET.get("status", LeaveRequest.Status.PENDING)
        if status not in dict(LeaveRequest.Status.choices):
            status = LeaveRequest.Status.PENDING

        requests = (
            LeaveRequest.objects.filter(company=request.company, status=status)
            .select_related("user", "policy", "decided_by")
            .order_by("start_date")
        )

        counts = {
            row["status"]: row["n"]
            for row in LeaveRequest.objects.filter(company=request.company)
            .values("status")
            .annotate(n=Count("id"))
        }
        tabs = [
            {
                "value": value,
                "label": label,
                "count": counts.get(value, 0),
                "is_active": value == status,
            }
            for value, label in LeaveRequest.Status.choices
        ]

        requests = list(requests)
        if status == LeaveRequest.Status.PENDING:
            for leave in requests:
                clash = service.clash_for(
                    request.company, leave.user, leave.start_date, leave.end_date, exclude_pk=leave.pk
                )
                leave.clash_people = clash["people"]
                leave.clash_text = service.clash_sentence(clash)

        context = _request_context(
            request,
            {
                "requests": requests,
                "status": status,
                "tabs": tabs,
                "decision_items": self._decision_items(request, requests),
            },
        )
        if request.headers.get("HX-Request") == "true":
            return render(request, "leave/partials/_approval_list.html", context)
        return render(request, self.template_name, context)

    def _decision_items(self, request, requests):
        """The approver dialog's data, as one payload for the whole page.

        Only pending requests are actionable, so only they get a payload entry.
        A single JSON blob plus one shared dialog beats a dialog per row: the
        queue can be a hundred requests long and a hundred hidden modals is a
        hundred forms for the browser to parse on every visit.
        """
        if str(LeaveRequest.Status.PENDING) != request.GET.get(
            "status", LeaveRequest.Status.PENDING
        ):
            return []
        items = []
        for leave in requests:
            preview = service.decision_preview(request.company, leave)
            clash = service.clash_for(
                request.company, leave.user, leave.start_date, leave.end_date, exclude_pk=leave.pk
            )
            items.append(
                {
                    "pk": leave.pk,
                    "who": leave.user.get_full_name() or leave.user.username,
                    "username": leave.user.username,
                    "policy": leave.policy.name,
                    "reason": leave.reason,
                    "start": leave.start_date.isoformat(),
                    "end": leave.end_date.isoformat(),
                    "span": leave.span_label,
                    "days": str(leave.days),
                    "days_label": leave.days_label,
                    "is_half_day": leave.is_half_day,
                    "paid": str(leave.split["paid"]),
                    "unpaid": str(leave.split["unpaid"]),
                    "split_label": leave.split_label,
                    "split_mode": leave.split_mode,
                    "auto_paid": str(preview["paid"]),
                    "auto_unpaid": str(preview["unpaid"]),
                    "auto_paid_label": preview["paid_label"],
                    "auto_unpaid_label": preview["unpaid_label"],
                    "reasons": preview["reasons"],
                    "clash_people": clash["people"],
                    "clash_text": service.clash_sentence(clash),
                    "approve_url": reverse(
                        "leave:decision", args=[leave.pk, "approve"]
                    ),
                    "reject_url": reverse(
                        "leave:decision", args=[leave.pk, "reject"]
                    ),
                }
            )
        return items


class LeaveDecisionView(LeaveApproverRequiredMixin, View):
    """Approve or reject a pending request.

    An approver decides three things, not one: whether it is approved, whether
    the days are paid, and (optionally) a different span than was applied for.
    All three land on the request, and the split is stored rather than left to
    be re-derived, so the payslip months later prices the same days this screen
    showed.
    """

    ACTIONS = {
        "approve": LeaveRequest.Status.APPROVED,
        "reject": LeaveRequest.Status.REJECTED,
    }

    @staticmethod
    def _back(request):
        # The Home approvals card posts here and wants to land back on Home.
        return redirect(safe_next(request.POST.get("next")) or "leave:approvals")

    def post(self, request, pk, action):
        if action not in self.ACTIONS:
            messages.error(request, "Unknown action.")
            return self._back(request)

        leave = get_object_or_404(LeaveRequest, pk=pk, company=request.company)
        if not leave.is_pending:
            messages.error(request, "That request has already been decided.")
            return self._back(request)

        who = leave.user.get_full_name() or leave.user.username
        if action == "reject":
            # A rejection has no paid/unpaid split to record -- nobody is going
            # anywhere -- so it takes the note and nothing else. The form is
            # still validated, because a rejection carrying an unparseable date
            # is a stale dialog, and silently ignoring the typo would decide a
            # request the approver was looking at a different one.
            form = LeaveDecisionForm(request.POST, company=request.company, leave=leave)
            # An unreadable date means a stale dialog, so decide nothing. The booking rules are not
            # checked: they would stop a request whose date has passed from ever being rejected.
            bad = [e for field in ("start_date", "end_date") for e in form.errors.get(field, [])
                   if request.POST.get(field)]
            if bad:
                messages.error(request, bad[0])
                return self._back(request)
            service.reject(leave, request.user, request.POST.get("note", ""))
            messages.success(request, f"Leave for {who} rejected.")
            return self._back(request)

        form = LeaveDecisionForm(request.POST, company=request.company, leave=leave)
        if not form.is_valid():
            for error in form.non_field_errors():
                messages.error(request, error)
            for field, errors in form.errors.items():
                if field in ("note", "split_mode"):
                    continue
                for error in errors:
                    messages.error(request, f"{field}: {error}")
            return self._back(request)

        service.approve(leave, request.user, form.cleaned_data)
        summary = f"{leave.split_label} of {leave.days_label}"
        messages.success(request, f"Leave for {who} approved — {summary}.")
        return self._back(request)

class LeavePolicyListView(CompanyAdminRequiredMixin, View):
    """Admin: the per-type allowance and spell cap."""

    template_name = "leave/policies.html"

    def get(self, request):
        context = _request_context(
            request,
            {
                "policies": service.policies_for(request.company),
                "model": LeavePolicy,
            },
        )
        if request.headers.get("HX-Request") == "true":
            return render(request, "leave/partials/_policy_table.html", context)
        return render(request, self.template_name, context)


class LeavePolicyCreateView(CompanyAdminRequiredMixin, View):
    """Admin: add a leave type.

    The policy screen's empty state has always told the admin to "add a leave
    type", but until now there was no route that could do it -- a company
    whose policies were all removed could never get one back.
    """

    def post(self, request):
        form = LeavePolicyForm(request.POST, instance=LeavePolicy(company=request.company))
        if form.is_valid():
            policy = form.save()
            service.log_policy(policy, request.user, created=True)
            messages.success(request, f"{policy.name} leave type added.")
        else:
            _report_errors(request, form)

        return redirect("leave:policies")


class LeavePolicyUpdateView(CompanyAdminRequiredMixin, View):
    def post(self, request, pk):
        policy = get_object_or_404(LeavePolicy, pk=pk, company=request.company)
        form = LeavePolicyForm(request.POST, instance=policy)
        if form.is_valid():
            form.save()
            service.log_policy(policy, request.user, created=False)
            messages.success(request, f"{policy.name} leave policy updated.")
        else:
            _report_errors(request, form)

        return redirect("leave:policies")

class LeaveCalendarView(CompanyMemberRequiredMixin, View):
    """Who is off when, for the whole team. Everyone in the workspace can see it;
    the type of leave is shown to approvers only."""

    def get(self, request):
        today = timezone.localdate()
        year, month = service.parse_month(request.GET.get("month"))
        cal = service.month_calendar(request.company, year, month, show_types=is_approver(request.user, request.company))
        prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
        next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
        return render(request, "leave/calendar.html", {
            "cal": cal,
            "month_label": cal["first"].strftime("%B %Y"),
            "prev_month": f"{prev_year:04d}-{prev_month:02d}",
            "next_month": f"{next_year:04d}-{next_month:02d}",
            "is_current": (year, month) == (today.year, today.month),
            "me_id": request.user.pk,
            "show_types": is_approver(request.user, request.company),
        })
