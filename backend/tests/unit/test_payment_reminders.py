from __future__ import annotations

import ast
from datetime import date
from decimal import Decimal
from pathlib import Path

from ccas.parser.result import ForeignCurrencyBalance
from ccas.services.payment_reminders import (
    build_due_reminder,
    render_reminder_message,
)
from ccas.storage.models import Bill, BillForeignBalance, ReminderChannel


def test_build_and_render_scheduled_and_test_reminders_with_foreign_balances() -> None:
    bill = Bill(
        id=7,
        bank_code="ESUN",
        billing_month="2026-06",
        total_amount=-63,
        due_date=date(2026, 6, 20),
        foreign_balances=[
            BillForeignBalance(
                currency="JPY",
                total_amount=Decimal("6000.00"),
                min_payment=Decimal("3500.00"),
            )
        ],
    )

    reminder = build_due_reminder(bill, 3)

    assert reminder.foreign_balances == (
        ForeignCurrencyBalance("JPY", Decimal("6000.00"), Decimal("3500.00")),
    )
    assert reminder.setting.enabled is True
    assert reminder.setting.days_before == (3, 1)
    assert reminder.setting.channel is ReminderChannel.TELEGRAM
    scheduled_message = render_reminder_message(reminder, "玉山銀行")
    expected = (
        "繳費提醒\n\n"
        "銀行：玉山銀行\n"
        "應繳金額：$-63 / JPY 6,000.00\n"
        "到期日：2026-06-20（3 天後到期）\n\n"
        "使用 /paid 7 標記已繳"
    )
    assert scheduled_message == expected
    assert render_reminder_message(reminder, "玉山銀行", is_test=True) == (
        "[測試] " + expected
    )


def test_scheduled_and_test_callers_use_shared_reminder_renderer() -> None:
    backend_root = Path(__file__).resolve().parents[2]
    caller_paths = (
        backend_root / "src/ccas/scheduler/reminders.py",
        backend_root / "src/ccas/api/routers/reminders_settings.py",
    )
    violations: list[str] = []

    for path in caller_paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(
                alias.name == "render_due_reminder" for alias in node.names
            ):
                violations.append(f"{path}: imports render_due_reminder")
            elif isinstance(node, ast.Call) and (
                isinstance(node.func, ast.Name)
                and node.func.id == "render_due_reminder"
                or isinstance(node.func, ast.Attribute)
                and node.func.attr == "render_due_reminder"
            ):
                violations.append(f"{path}: calls render_due_reminder")

    assert not violations, (
        "Use ccas.services.payment_reminders.render_reminder_message instead: "
        + "; ".join(violations)
    )
