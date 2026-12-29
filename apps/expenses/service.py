"""Expense list figures and every change with its side effects, shared by the HTML pages and the web API.
Callers check that the person is an owner or admin. Amounts are whole paise."""
import csv
from decimal import Decimal

from django.db.models import Count, Sum
from django.http import HttpResponse
from django.utils import timezone

from apps.dashboards.service import log_activity

LIST_LIMIT = 200


def format_paise(paise):
    sign = "-" if paise < 0 else ""
    rupees, p = divmod(abs(paise), 100)
    s = str(rupees)
    # Indian grouping: last three digits, then pairs.
    head, tail = s[:-3], s[-3:]
    if head:
        pairs = []
        while len(head) > 2:
            pairs.insert(0, head[-2:])
            head = head[:-2]
        s = ",".join(([head] if head else []) + pairs + [tail])
    return f"{sign}₹{s}.{p:02d}" if p else f"{sign}₹{s}"


def add_comment(expense, author, body):
    """Save a comment on an expense and tell the other owners and admins.

    Only owners and admins can open the ledger, so they are the only people who
    could ever read the thread. `notify` skips `author` by itself.
    """
    from apps.accounts.models import Membership
    from apps.expenses.models import ExpenseComment
    from apps.notifications import service as notifications
    from apps.notifications.models import Notification

    comment = ExpenseComment.objects.create(
        company=expense.company, expense=expense, author=author, body=body
    )
    who = author.get_full_name() or author.username
    admins = [
        m.user
        for m in Membership.objects.filter(
            company=expense.company, role__in=(Membership.Role.OWNER, Membership.Role.ADMIN)
        ).select_related("user")
    ]
    notifications.notify_many(
        admins,
        company=expense.company,
        kind=Notification.Kind.COMMENT,
        title=f"{who} commented on {expense.category_label} ({format_paise(expense.amount_paise)})",
        body=" ".join(body.split())[:140],
        url=f"/expenses/{expense.pk}/#discussion",
        actor=author,
    )
    return comment


def _who(user):
    return user.get_full_name() or user.username


def _log(expense, actor, event, title, **kw):
    log_activity(expense.company, event, title, actor=actor, target_content_type="expense",
                 target_object_id=expense.pk, **kw)


def ledger(company, f):
    """The list page for the filters `f`: rows (at most LIST_LIMIT) and the totals around them, in paise."""
    from apps.accounts.models import User
    from apps.expenses.filters import Filters, cycle_key
    from apps.expenses.models import Expense

    every = Expense.objects.filter(company=company)
    qs = f.apply(every)
    order = ("date", "id") if f.oldest_first else ("-date", "-id")
    rows = list(qs.order_by(*order).select_related("paid_by").annotate(comment_count=Count("comments"))[:LIST_LIMIT])

    paid = list(qs.values("paid_by").annotate(t=Sum("amount_paise")).order_by("-t"))
    people = User.objects.in_bulk([r["paid_by"] for r in paid])
    waiting = set(qs.filter(to_salary=False, paid_in_run__isnull=True, repaid_on__isnull=True)
                  .values_list("paid_by", flat=True))
    by_person = [{"pk": r["paid_by"], "name": _who(people[r["paid_by"]]), "user": people[r["paid_by"]],
                  "total": r["t"], "can_add": r["paid_by"] in waiting} for r in paid]

    labels = dict(Expense.Category.choices)
    by_category = [{"name": r["category_other"] or labels[r["category"]], "total": r["t"]}
                   for r in qs.values("category", "category_other").annotate(t=Sum("amount_paise")).order_by("-t")]

    # Pay cycles (27th to 26th), newest first, not calendar months.
    months = sorted({cycle_key(d) for d in every.values_list("date", flat=True).distinct()}, reverse=True)
    current = cycle_key(timezone.localdate())
    if current not in months:
        months.insert(0, current)
    if f.month != "all" and f.month not in months:
        months.append(f.month)
    # Cycles that still owe someone money: not repaid by hand, not taken by a payroll run.
    owed = {}
    for d, amount in every.filter(repaid_on__isnull=True, paid_in_run__isnull=True).values_list("date", "amount_paise"):
        row = owed.setdefault(cycle_key(d), [0, 0])
        row[0] += 1
        row[1] += amount
    to_pay = [{"value": k, "label": Filters({"month": k}).period_label, "count": n, "total": t}
              for k, (n, t) in sorted(owed.items(), reverse=True)]
    return {
        "filters": f, "rows": rows, "count": qs.count(), "total": qs.aggregate(t=Sum("amount_paise"))["t"] or 0,
        "by_person": by_person, "by_category": by_category, "to_pay": to_pay,
        "months": [{"value": m, "label": Filters({"month": m}).period_label} for m in months],
    }


def _csv_safe(text):
    """A spreadsheet runs a cell that starts with = + - @ as a formula."""
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def export_csv(company, f):
    from apps.expenses.models import Expense

    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="expenses-{f.month}.csv"'
    w = csv.writer(resp)
    w.writerow(["Date", "Category", "Paid by", "Amount (INR)", "Details"])
    total = 0
    for e in f.apply(Expense.objects.filter(company=company)).select_related("paid_by").order_by("date", "id"):
        total += e.amount_paise
        w.writerow([e.date.isoformat(), _csv_safe(e.category_label), _csv_safe(_who(e.paid_by)),
                    f"{e.amount_paise / 100:.2f}", _csv_safe(e.note)])
    w.writerow(["", "", "Total", f"{total / 100:.2f}", ""])
    return resp


def form_values(expense):
    """The expense as `ExpenseForm` data, for the edit screen and partial changes."""
    return {
        "amount": Decimal(expense.amount_paise) / 100,
        "paid_by": expense.paid_by_id,
        "date": expense.date,
        "category": expense.category,
        "category_other": expense.category_other,
        "note": expense.note,
    }


def save_expense(form, company, actor, expense=None):
    """Create or change, from a valid `ExpenseForm`."""
    from apps.expenses.models import Expense

    d = form.cleaned_data
    created = expense is None
    expense = expense or Expense(company=company, created_by=actor)
    expense.amount_paise = int((d["amount"] * 100).to_integral_value())
    expense.date = d["date"]
    expense.category = d["category"]
    expense.category_other = d["category_other"].strip()
    expense.note = d["note"].strip()
    expense.paid_by = d["paid_by"]
    expense.save()
    if created:
        _log(expense, actor, "expense_added",
             f"Expense added: {expense.category_label} ({format_paise(expense.amount_paise)})",
             metadata={"paid_by": expense.paid_by_id, "amount_paise": expense.amount_paise})
    else:
        _log(expense, actor, "expense_edited", f"Expense edited: {expense.category_label}")
    return expense


def delete_expense(expense, actor):
    title, company = expense.category_label, expense.company
    expense.delete()
    log_activity(company, "expense_deleted", f"Expense deleted: {title}", actor=actor, target_content_type="expense")


def salary_problem(expense):
    if expense.paid_in_run_id:
        return "This expense is already on a payslip."
    if expense.repaid_on:
        return "This was already paid back directly. Undo that first."
    return None


def set_salary(expense, to_salary, actor):
    """Repay through the next payslip, or not. The caller checks `salary_problem`."""
    expense.to_salary = to_salary
    expense.save(update_fields=["to_salary"])
    _log(expense, actor, "expense_salary",
         f"Expense {'added to' if to_salary else 'taken off'} salary: {expense.category_label}",
         metadata={"paid_by": expense.paid_by_id, "to_salary": to_salary})


def set_repaid(expense, repaid, actor):
    """Paid back by hand today, or not. Replaces a pending salary mark. The caller refuses a payslip's row."""
    expense.repaid_on = timezone.localdate() if repaid else None
    expense.to_salary = False
    expense.save(update_fields=["repaid_on", "to_salary"])
    _log(expense, actor, "expense_repaid",
         f"Expense {'paid back' if repaid else 'marked not paid back'}: {expense.category_label}",
         metadata={"paid_by": expense.paid_by_id, "repaid": repaid})


def repay_all(company, actor, f, paid_by_id, direct):
    """Every still-unpaid expense of one person inside the filters: (how many, their name)."""
    from apps.accounts.models import User
    from apps.expenses.models import Expense

    qs = f.apply(Expense.objects.filter(company=company, paid_by_id=paid_by_id or 0))
    ids = list(qs.filter(to_salary=False, paid_in_run__isnull=True, repaid_on__isnull=True).values_list("pk", flat=True))
    if not ids:
        return 0, ""
    Expense.objects.filter(pk__in=ids).update(**({"repaid_on": timezone.localdate()} if direct else {"to_salary": True}))
    who = _who(User.objects.get(pk=paid_by_id))
    log_activity(
        company, "expense_salary",
        f"{len(ids)} expense(s) {'paid back to' if direct else 'added to'} {who}{'' if direct else chr(39) + 's salary'}",
        actor=actor, metadata={"paid_by": paid_by_id, "expense_ids": ids},
    )
    return len(ids), who


def comment(expense, actor, body):
    row = add_comment(expense, actor, body)
    _log(expense, actor, "expense_commented", f"Comment on expense: {expense.category_label}")
    return row


def delete_comment(comment_row, actor):
    expense = comment_row.expense
    comment_row.delete()
    _log(expense, actor, "expense_comment_deleted", f"Comment deleted on expense: {expense.category_label}")
