from django.contrib import messages
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from apps.accounts.models import User
from apps.core.mixins import CompanyAdminRequiredMixin
from apps.expenses import service
from apps.expenses.filters import Filters, row_id
from apps.expenses.forms import CommentForm, ExpenseForm, display_name
from apps.expenses.models import Expense, ExpenseComment


class ExpenseAccessMixin(CompanyAdminRequiredMixin):
    """Owners and admins only: the ledger is not shown to anyone else."""

    def expense_or_404(self, pk):
        try:
            return Expense.objects.select_related("paid_by").get(pk=pk, company=self.request.company)
        except Expense.DoesNotExist:
            raise Http404


class ExpenseListView(ExpenseAccessMixin, View):
    def get(self, request, form=None):
        return self.render(request, form or ExpenseForm(company=request.company, user=request.user))

    def post(self, request):
        form = ExpenseForm(request.POST, company=request.company, user=request.user)
        if not form.is_valid():
            return self.render(request, form)
        e = service.save_expense(form, request.company, request.user)
        messages.success(request, f"Added {e.category_label}.")
        return redirect("expenses:expense_list")

    def render(self, request, form):
        every = Expense.objects.filter(company=request.company)
        data = service.ledger(request.company, Filters(request.GET))
        rows = data["rows"]
        for e in rows:
            e.amount_label = service.format_paise(e.amount_paise)
        labelled = lambda items: [{**{k: v for k, v in i.items() if k != "user"},
                                  "total": service.format_paise(i["total"])} for i in items]
        return render(request, "expenses/index.html", {
            "form": form,
            "rows": rows,
            "has_any": every.exists(),
            "f": data["filters"],
            "count": data["count"],
            "total": service.format_paise(data["total"]),
            "by_person": labelled(data["by_person"]),
            "by_category": labelled(data["by_category"]),
            "to_pay": labelled(data["to_pay"]),
            "months": data["months"],
            "categories": Expense.Category.choices,
            "payers": [{"pk": u.pk, "name": display_name(u)} for u in User.objects.filter(
                pk__in=every.values_list("paid_by", flat=True).distinct())],
            "limited": len(rows) == service.LIST_LIMIT,
        })


class ExpenseExportView(ExpenseAccessMixin, View):
    def get(self, request):
        return service.export_csv(request.company, Filters(request.GET))


def _discussion_url(expense):
    return reverse("expenses:expense_edit", args=[expense.pk]) + "#discussion"


class ExpenseEditView(ExpenseAccessMixin, View):
    def page(self, request, expense, form):
        comments = expense.comments.select_related("author")
        return render(request, "expenses/edit.html", {
            "form": form, "expense": expense, "comments": comments, "comment_form": CommentForm(),
        })

    def get(self, request, pk, form=None):
        e = self.expense_or_404(pk)
        form = form or ExpenseForm(company=request.company, user=request.user, initial=service.form_values(e))
        return self.page(request, e, form)

    def post(self, request, pk):
        e = self.expense_or_404(pk)
        if e.paid_in_run_id:
            messages.error(request, "This expense is already on a payslip and can no longer be edited.")
            return redirect("expenses:expense_edit", pk=e.pk)
        form = ExpenseForm(request.POST, company=request.company, user=request.user)
        if not form.is_valid():
            return self.page(request, e, form)
        service.save_expense(form, request.company, request.user, e)
        messages.success(request, f"Saved {e.category_label}.")
        return redirect("expenses:expense_list")


class ExpenseDeleteView(ExpenseAccessMixin, View):
    def post(self, request, pk):
        e = self.expense_or_404(pk)
        if e.paid_in_run_id:
            messages.error(request, "This expense is already on a payslip and cannot be deleted.")
            return redirect("expenses:expense_edit", pk=e.pk)
        title = e.category_label
        service.delete_expense(e, request.user)
        messages.success(request, f"Deleted {title}.")
        return redirect("expenses:expense_list")


class ExpenseSalaryView(ExpenseAccessMixin, View):
    """Flip "repay through salary". Once a payslip has taken it, it is fixed."""

    def post(self, request, pk):
        e = self.expense_or_404(pk)
        problem = service.salary_problem(e)
        if problem:
            messages.error(request, problem)
            return redirect("expenses:expense_edit", pk=e.pk)
        service.set_salary(e, not e.to_salary, request.user)
        who = display_name(e.paid_by)
        messages.success(
            request,
            f"{e.category_label} will be added to {who}'s next payslip." if e.to_salary
            else f"{e.category_label} will not be added to salary.",
        )
        return redirect("expenses:expense_edit", pk=e.pk)


class ExpenseRepaidView(ExpenseAccessMixin, View):
    """Flip "paid back directly". Replaces a pending salary mark; a payslip's is fixed."""

    def post(self, request, pk):
        e = self.expense_or_404(pk)
        if e.paid_in_run_id:
            messages.error(request, "This expense is already on a payslip.")
            return redirect("expenses:expense_edit", pk=e.pk)
        service.set_repaid(e, not e.repaid_on, request.user)
        messages.success(request, f"{e.category_label} marked as paid back to {display_name(e.paid_by)}." if e.repaid_on
                         else f"{e.category_label} is not marked as paid back any more.")
        return redirect("expenses:expense_edit", pk=e.pk)


class ExpenseSalaryAllView(ExpenseAccessMixin, View):
    """Add every unpaid expense of one person, in the filters shown, to their salary."""

    def post(self, request):
        f = Filters(request.POST)
        direct = request.POST.get("mode") == "direct"
        count, who = service.repay_all(request.company, request.user, f, row_id(request.POST.get("paid_by", "")), direct)
        if count:
            noun = f"{count} expense{'s' if count != 1 else ''}"
            messages.success(request, f"{noun} marked as paid back to {who}." if direct else f"{noun} will be added to {who}'s next payslip.")
        else:
            messages.info(request, "Nothing left to add for that person here.")
        return redirect(f"{reverse('expenses:expense_list')}?{Filters(request.POST).query}")


class ExpenseCommentView(ExpenseAccessMixin, View):
    """Add a comment to an expense's thread (owners and admins, like the ledger)."""

    def post(self, request, pk):
        e = self.expense_or_404(pk)
        form = CommentForm(request.POST)
        if form.is_valid():
            service.comment(e, request.user, form.cleaned_data["body"])
            messages.success(request, "Comment added.")
        else:
            messages.error(request, form.errors["body"][0])
        return redirect(_discussion_url(e))


class ExpenseCommentDeleteView(ExpenseAccessMixin, View):
    """Delete your own comment. Nobody can delete somebody else's, owners included."""

    def post(self, request, pk, comment_pk):
        e = self.expense_or_404(pk)
        comment = get_object_or_404(ExpenseComment, pk=comment_pk, expense=e, company=request.company)
        if comment.author_id != request.user.pk:
            return HttpResponseForbidden("You can only delete your own comments.")
        service.delete_comment(comment, request.user)
        messages.success(request, "Comment deleted.")
        return redirect(_discussion_url(e))
