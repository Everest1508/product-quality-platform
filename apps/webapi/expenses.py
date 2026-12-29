"""The expense ledger, for owners and admins only. Money is decimal text in rupees.

Figures and every change are `apps.expenses.service`; field rules are the website's forms.
An expense already on a payslip is frozen.
"""
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.response import Response

from apps.expenses import service
from apps.expenses.filters import Filters
from apps.expenses.forms import CommentForm, ExpenseForm, members_of
from apps.expenses.models import Expense, ExpenseComment
from apps.webapi.base import CompanyAdminAPIView
from apps.webapi.errors import ApiError
from apps.webapi.team import _check
from apps.webapi.tickets import ERRORS, MAX_ID, WRITE_ERRORS, PersonSerializer, _read

CONFLICT = {409: ERRORS[404]}


def _rupees(paise):
    sign = "-" if paise < 0 else ""
    return f"{sign}{abs(paise) // 100}.{abs(paise) % 100:02d}"


@extend_schema_field(OpenApiTypes.STR)
class MoneyField(serializers.Field):
    """Whole paise out as rupees, such as "1234.50"."""

    def __init__(self, **kwargs):
        super().__init__(read_only=True, **kwargs)

    def to_representation(self, paise):
        return _rupees(paise)



class ExpenseSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    amount = MoneyField(source="amount_paise", help_text="Rupees, as text.")
    date = serializers.DateField()
    category = serializers.ChoiceField(choices=Expense.Category.choices)
    category_other = serializers.CharField(allow_blank=True)
    label = serializers.CharField(source="category_label")
    note = serializers.CharField(allow_blank=True)
    paid_by = PersonSerializer()
    to_salary = serializers.BooleanField(help_text="Will be repaid on the next payslip.")
    repaid_on = serializers.DateField(allow_null=True, help_text="Paid back by hand.")
    on_payslip = serializers.SerializerMethodField(help_text="On a payslip: frozen.")
    comment_count = serializers.SerializerMethodField()

    def get_on_payslip(self, expense) -> bool:
        return bool(expense.paid_in_run_id)

    def get_comment_count(self, expense) -> int:
        count = getattr(expense, "comment_count", None)
        return expense.comments.count() if count is None else count


class ExpenseCommentSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    author = PersonSerializer(allow_null=True)
    body = serializers.CharField()
    created_at = serializers.DateTimeField()
    can_delete = serializers.BooleanField()


class ExpenseDetailSerializer(serializers.Serializer):
    expense = ExpenseSerializer()
    comments = ExpenseCommentSerializer(many=True, help_text="Oldest first.")


class MonthSerializer(serializers.Serializer):
    month = serializers.CharField(source="value", help_text="The pay cycle, named by the month it ends in.")
    label = serializers.CharField()


class OwedSerializer(MonthSerializer):
    count = serializers.IntegerField()
    total = MoneyField()


class PayerTotalSerializer(serializers.Serializer):
    person = PersonSerializer(source="user")
    total = MoneyField()
    can_add = serializers.BooleanField(help_text="Has expenses salary-all would still take.")


class CategoryTotalSerializer(serializers.Serializer):
    name = serializers.CharField()
    total = MoneyField()


class LedgerSerializer(serializers.Serializer):
    month = serializers.CharField(help_text="The cycle shown, or all.")
    period_label = serializers.CharField()
    results = ExpenseSerializer(many=True, help_text=f"At most {service.LIST_LIMIT}, newest first unless `sort=date`.")
    count = serializers.IntegerField()
    limited = serializers.BooleanField()
    total = MoneyField(help_text="Of everything matching, not only the rows sent.")
    by_person = PayerTotalSerializer(many=True)
    by_category = CategoryTotalSerializer(many=True)
    to_pay = OwedSerializer(many=True, help_text="Cycles that still owe someone, whatever the filters.")
    months = MonthSerializer(many=True)
    people = PersonSerializer(many=True, help_text="Who can be chosen as paid_by.")


class ExpenseEditSerializer(serializers.Serializer):
    """On PATCH send only what changes."""
    amount = serializers.CharField(required=False, allow_blank=True, help_text="Rupees. Commas are fine.")
    paid_by = serializers.IntegerField(required=False, max_value=MAX_ID, help_text="A user id from people.")
    date = serializers.CharField(required=False, allow_blank=True)
    category = serializers.CharField(required=False)
    category_other = serializers.CharField(required=False, allow_blank=True, help_text="Needed for other.")
    note = serializers.CharField(required=False, allow_blank=True)


class SalaryFlagSerializer(serializers.Serializer):
    to_salary = serializers.BooleanField()


class RepaidFlagSerializer(serializers.Serializer):
    repaid = serializers.BooleanField()


class ExpenseCommentBodySerializer(serializers.Serializer):
    body = serializers.CharField(required=False, default="", allow_blank=True)


class SalaryAllSerializer(serializers.Serializer):
    paid_by = serializers.IntegerField(min_value=1, max_value=MAX_ID)
    mode = serializers.ChoiceField(choices=["salary", "direct"], help_text="direct: paid back by hand today.")
    month = serializers.CharField(required=False, help_text="As the list. Default the current cycle.")
    category = serializers.CharField(required=False, default="", allow_blank=True)
    q = serializers.CharField(required=False, default="", allow_blank=True)


class CountSerializer(serializers.Serializer):
    count = serializers.IntegerField()


FILTERS = [OpenApiParameter("month", str, description="YYYY-MM pay cycle or all. Default the current cycle."),
           OpenApiParameter("category", str, enum=Expense.Category.values), OpenApiParameter("paid_by", int),
           OpenApiParameter("q", str)]


def _expense(request, pk):
    return get_object_or_404(Expense.objects.select_related("paid_by"), pk=pk if pk < MAX_ID else 0,
                             company=request.company)


def _unfrozen(expense):
    if expense.paid_in_run_id:
        raise ApiError("conflict", "This expense is already on a payslip.", 409)


def _one(expense, status=200):
    expense = Expense.objects.select_related("paid_by").get(pk=expense.pk)
    return Response(ExpenseSerializer(expense).data, status=status)


def _detail(request, expense, status=200):
    comments = list(expense.comments.select_related("author"))
    for row in comments:
        row.can_delete = row.author_id == request.user.pk
    return Response(ExpenseDetailSerializer({"expense": expense, "comments": comments}).data, status=status)


def _save(request, data, expense=None):
    form = ExpenseForm(data, company=request.company, user=request.user)
    _check(form)
    return service.save_expense(form, request.company, request.user, expense)


SORT = OpenApiParameter("sort", str, enum=["date", "-date"], description="date is oldest first. Default -date.")


class ExpenseListView(CompanyAdminAPIView):
    @extend_schema(operation_id="expenses_list", parameters=[*FILTERS, SORT], responses={200: LedgerSerializer, **ERRORS})
    def get(self, request):
        filters = Filters(request.GET)
        data = service.ledger(request.company, filters)
        return Response(LedgerSerializer({
            **data, "month": filters.month, "period_label": filters.period_label, "results": data["rows"],
            "limited": data["count"] > len(data["rows"]), "people": members_of(request.company),
        }).data)

    @extend_schema(request=ExpenseEditSerializer, responses={201: ExpenseSerializer, **WRITE_ERRORS})
    def post(self, request):
        """paid_by defaults to you, date to today and category to tea."""
        data = {"paid_by": request.user.pk, "date": timezone.localdate().isoformat(), "category": "tea",
                **_read(ExpenseEditSerializer, request)}
        return _one(_save(request, data), status=201)


class ExpenseDetailView(CompanyAdminAPIView):
    @extend_schema(responses={200: ExpenseDetailSerializer, **ERRORS})
    def get(self, request, pk):
        return _detail(request, _expense(request, pk))

    @extend_schema(request=ExpenseEditSerializer, responses={200: ExpenseSerializer, **WRITE_ERRORS, **CONFLICT})
    def patch(self, request, pk):
        expense = _expense(request, pk)
        _unfrozen(expense)
        changes = _read(ExpenseEditSerializer, request, partial=True)
        if changes:
            _save(request, {**service.form_values(expense), **changes}, expense)
        return _one(expense)

    @extend_schema(responses={204: None, **ERRORS, **CONFLICT})
    def delete(self, request, pk):
        expense = _expense(request, pk)
        _unfrozen(expense)
        service.delete_expense(expense, request.user)
        return Response(status=204)


class SalaryView(CompanyAdminAPIView):
    @extend_schema(request=SalaryFlagSerializer, responses={200: ExpenseSerializer, **WRITE_ERRORS, **CONFLICT})
    def post(self, request, pk):
        """Sets whether the next payslip repays it (not a flip)."""
        expense = _expense(request, pk)
        wanted = _read(SalaryFlagSerializer, request)["to_salary"]
        problem = service.salary_problem(expense)
        if problem:
            raise ApiError("conflict", problem, 409)
        if wanted != expense.to_salary:
            service.set_salary(expense, wanted, request.user)
        return _one(expense)


class RepaidView(CompanyAdminAPIView):
    @extend_schema(request=RepaidFlagSerializer, responses={200: ExpenseSerializer, **WRITE_ERRORS, **CONFLICT})
    def post(self, request, pk):
        """Sets whether it was paid back by hand. Marking it clears the salary mark."""
        expense = _expense(request, pk)
        wanted = _read(RepaidFlagSerializer, request)["repaid"]
        _unfrozen(expense)
        if wanted != bool(expense.repaid_on):
            service.set_repaid(expense, wanted, request.user)
        return _one(expense)


class CommentListView(CompanyAdminAPIView):
    @extend_schema(request=ExpenseCommentBodySerializer, responses={201: ExpenseDetailSerializer, **WRITE_ERRORS})
    def post(self, request, pk):
        expense = _expense(request, pk)
        form = CommentForm(_read(ExpenseCommentBodySerializer, request))
        _check(form)
        service.comment(expense, request.user, form.cleaned_data["body"])
        return _detail(request, expense, status=201)


class CommentView(CompanyAdminAPIView):
    @extend_schema(responses={204: None, **ERRORS})
    def delete(self, request, pk, comment_pk):
        """Only your own."""
        expense = _expense(request, pk)
        row = get_object_or_404(ExpenseComment, pk=comment_pk if comment_pk < MAX_ID else 0, expense=expense,
                                company=request.company)
        if row.author_id != request.user.pk:
            raise ApiError("forbidden", "You can only delete your own comments.", 403)
        service.delete_comment(row, request.user)
        return Response(status=204)


class SalaryAllView(CompanyAdminAPIView):
    @extend_schema(request=SalaryAllSerializer, responses={200: CountSerializer, **WRITE_ERRORS})
    def post(self, request):
        """Every still-unpaid expense of one person inside these filters."""
        data = _read(SalaryAllSerializer, request)
        params = {k: data[k] for k in ("month", "category", "q") if k in data}
        count, _ = service.repay_all(request.company, request.user, Filters(params), data["paid_by"],
                                     data["mode"] == "direct")
        return Response(CountSerializer({"count": count}).data)


class ExportView(CompanyAdminAPIView):
    @extend_schema(parameters=FILTERS, responses={(200, "text/csv"): OpenApiTypes.BINARY, **ERRORS})
    def get(self, request):
        """The CSV file for these filters. Use a plain link."""
        return service.export_csv(request.company, Filters(request.GET))
