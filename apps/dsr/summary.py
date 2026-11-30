"""The text behind "Copy summary" on the DSR pages, shared with the web API."""
from decimal import Decimal

from apps.dsr.duration import format_hm


def _where(entry):
    # Ticket entries already name the product in their text.
    return f"[{entry.product.name}] " if entry.product and f"[{entry.product.name}]" not in entry.task_name else ""


def sheet_summary(person, day, entries):
    """One person's day."""
    total = sum((e.hours_spent for e in entries), Decimal("0.00"))
    done = sum(1 for e in entries if e.status == "completed")
    lines = [
        f"📅 DSR: {person.get_full_name() or person.username} — {day.strftime('%b %d, %Y')}",
        f"⏱ Total Time: {format_hm(total)} | Tasks Completed: {done}",
        "-" * 50,
    ]
    for index, e in enumerate(entries, 1):
        auto = "[AUTO] " if e.is_auto_logged else ""
        lines.append(f"{index}. {auto}{_where(e)}{e.task_name} ({e.get_category_display()}) - "
                     f"{format_hm(e.hours_spent)} [{e.get_status_display()}]")
        if e.notes:
            lines.append(f"   Note: {e.notes}")
    if not entries:
        lines.append("No tasks recorded for this date.")
    return "\n".join(lines)


def log_summary(entries, everyone):
    """A span of days: a line per day, then a line per task. `entries` are newest day first."""
    if not entries:
        return "No tasks recorded for this period."
    days = {}
    for e in entries:
        days.setdefault(e.date, []).append(e)
    lines = []
    for day, rows in days.items():
        total = sum((e.hours_spent for e in rows), Decimal("0.00"))
        lines.append(f"📅 {day.strftime('%a, %-d %b')}: {format_hm(total) if total else '0m'}, "
                     f"{len(rows)} task{'s' if len(rows) != 1 else ''}")
    for e in entries:
        who = f"{e.user.get_full_name() or e.user.username}: " if everyone else ""
        lines.append(f"- {e.date.strftime('%-d %b')} {who}{_where(e)}{e.task_name} ({e.get_category_display()}) - "
                     f"{format_hm(e.hours_spent)} [{e.get_status_display()}]")
    return "\n".join(lines)
