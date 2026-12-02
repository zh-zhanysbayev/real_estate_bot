"""Математика выгодности цены.

Все расчёты (скидка к средней цене, статус сделки, сортировка) выполняются здесь, в обычном коде.
Нейросеть получает готовые числа и не пересчитывает их: она только объясняет причину скидки.
"""

from __future__ import annotations

from typing import Any

# Пороги статусов в процентах скидки к средней рыночной цене.
SUPER_DEAL_ABOVE = 10.0  # скидка > 10%      -> Супер-цена
GOOD_DEAL_FROM = 5.0  # скидка 5-10%       -> Хорошая цена
MARKET_FROM = 0.0  # скидка 0-5% (не ниже 0) -> Рыночная цена; меньше 0 -> Дорого


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def calculate_discount(price: Any, avg_price: Any) -> float | None:
    """Скидка к средней цене в процентах, округлённая до 0.1.

    calculate_discount(46_250_000, 50_000_000) -> 7.5
    Положительное значение — цена ниже средней, отрицательное — переплата.
    Если посчитать нельзя (нет цены, нет средней, средняя <= 0) — None.
    """
    if not _is_number(price) or not _is_number(avg_price) or avg_price <= 0 or price < 0:
        return None
    discount = round((avg_price - price) / avg_price * 100, 1)
    return discount + 0.0  # убирает -0.0


def categorize_deal(discount_pct: float | None) -> str | None:
    """Статус сделки по проценту скидки; None, если скидка не посчитана.

    > 10%   -> "🔥 Супер-цена"
    5-10%   -> "✅ Хорошая цена"
    0-5%    -> "⚖️ Рыночная цена"
    < 0     -> "❌ Дорого" (переплата)
    """
    if discount_pct is None:
        return None
    if discount_pct > SUPER_DEAL_ABOVE:
        return "🔥 Супер-цена"
    if discount_pct >= GOOD_DEAL_FROM:
        return "✅ Хорошая цена"
    if discount_pct >= MARKET_FROM:
        return "⚖️ Рыночная цена"
    return "❌ Дорого"


def sort_by_discount(listings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Самые выгодные первыми: по убыванию calculated_discount, при равенстве — по рейтингу.

    Объявления без посчитанной скидки идут в конце.
    """

    def key(item: dict[str, Any]) -> tuple[float, float]:
        discount = item.get("calculated_discount")
        rating = item.get("rating")
        return (
            float(discount) if _is_number(discount) else float("-inf"),
            float(rating) if _is_number(rating) else 0.0,
        )

    return sorted(listings, key=key, reverse=True)


def format_money_short(amount: Any) -> str:
    """45_000_000 -> '45 млн'; 45_500_000 -> '45.5 млн'; 850_000 -> '850 тыс'; 12_345 -> '12 345'."""
    if not _is_number(amount):
        return "не указана"
    if abs(amount) >= 1_000_000:
        return f"{amount / 1_000_000:.1f}".rstrip("0").rstrip(".") + " млн"
    if abs(amount) >= 100_000:
        return f"{amount / 1000:.0f} тыс"
    return f"{amount:,.0f}".replace(",", " ")


def format_percent(value: float) -> str:
    """7.5 -> '7.5', 10.0 -> '10' (без лишнего '.0')."""
    return f"{value:g}"
