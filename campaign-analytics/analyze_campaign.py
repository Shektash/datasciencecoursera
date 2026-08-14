#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Анализ результатов рекламной кампании.

Читает CSV-выгрузку (Яндекс.Директ, Google Ads, VK Реклама, Meta Ads или любой
другой источник со схожими колонками), считает стандартные метрики
эффективности и собирает два отчёта:

    reports/campaign_report.md     — текстовая сводка
    reports/campaign_report.html   — визуальный дашборд (self-contained)

Зависимостей нет — только стандартная библиотека Python 3.8+.

Пример:
    python3 analyze_campaign.py --input data/sample_campaign.csv \\
        --target-roas 2.5 --margin 0.45
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Разбор входного файла
# --------------------------------------------------------------------------- #

#: Как называются нужные колонки в реальных выгрузках. Заголовок приводится к
#: нижнему регистру, пробелы/точки/подчёркивания схлопываются — поэтому
#: "Показы", "impressions", "Impr." и "IMPRESSIONS" попадают в один слот.
FIELD_ALIASES: Dict[str, Sequence[str]] = {
    "date": ("date", "day", "дата", "день", "datestart", "reportingstarts", "период"),
    "campaign": ("campaign", "campaignname", "кампания", "названиекампании", "рекламнаякампания"),
    "channel": ("channel", "source", "канал", "источник", "network", "publisherplatform", "площадка"),
    "impressions": ("impressions", "impr", "показы", "показов", "shows"),
    "clicks": ("clicks", "клики", "кликов", "переходы", "linkclicks"),
    "cost": ("cost", "spend", "расход", "расходы", "затраты", "стоимость", "amountspent", "косты"),
    "conversions": ("conversions", "conv", "конверсии", "конверсий", "заказы", "лиды", "results", "purchases", "целевыевизиты"),
    "revenue": ("revenue", "convvalue", "conversionvalue", "доход", "выручка", "purchasevalue", "доходность"),
}

NUMERIC_FIELDS = ("impressions", "clicks", "cost", "conversions", "revenue")

DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d", "%d-%m-%Y", "%Y%m%d")

_EMPTY = {"", "-", "--", "—", "–", "n/a", "na", "null", "none", "нет данных"}


def normalize_header(raw: str) -> str:
    """'Ср. цена клика (₽)' -> 'срценакликаруб' — для сопоставления с алиасами."""
    lowered = (raw or "").strip().lower().replace("ё", "е")
    return re.sub(r"[^0-9a-zа-я]+", "", lowered)


def parse_number(raw: object) -> float:
    """Понимает '1 234,56', '1,234.56', '1234.56', '12 %', '—'."""
    if raw is None:
        return 0.0
    text = str(raw).strip().replace(" ", "").replace(" ", "")
    if text.lower() in _EMPTY:
        return 0.0
    text = re.sub(r"[^\d,.\-]", "", text)
    if not text or text == "-":
        return 0.0

    has_comma, has_dot = "," in text, "." in text
    if has_comma and has_dot:
        # Десятичный разделитель — тот, что стоит правее.
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif has_comma:
        head, _, tail = text.rpartition(",")
        # "1,234" — почти всегда разделитель тысяч; "12,5" — десятичная дробь.
        text = head + tail if (text.count(",") > 1 or len(tail) == 3) else head + "." + tail
    try:
        return float(text)
    except ValueError:
        return 0.0


def parse_date(raw: object) -> Optional[datetime]:
    text = str(raw or "").strip()
    if not text:
        return None
    text = text.split("T")[0].split(" ")[0]
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


class InputError(Exception):
    """Файл прочитать можно, но работать с ним нельзя."""


def sniff_dialect(path: Path) -> csv.Dialect:
    sample = path.read_text(encoding="utf-8-sig", errors="replace")[:8192]
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        return csv.excel


def load_rows(path: Path) -> Tuple[List[dict], Dict[str, str]]:
    """CSV -> (нормализованные строки, карта 'слот -> исходный заголовок')."""
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh, dialect=sniff_dialect(path))
        headers = reader.fieldnames or []
        if not headers:
            raise InputError(f"В файле {path} нет заголовков.")

        mapping: Dict[str, str] = {}
        for slot, aliases in FIELD_ALIASES.items():
            for header in headers:
                if normalize_header(header) in aliases:
                    mapping[slot] = header
                    break

        if "cost" not in mapping:
            raise InputError(
                "Не найдена колонка расхода. Ожидается один из заголовков: "
                + ", ".join(FIELD_ALIASES["cost"])
                + f".\nВ файле есть: {', '.join(headers)}"
            )

        rows: List[dict] = []
        for raw in reader:
            row = {slot: parse_number(raw.get(col)) for slot, col in mapping.items() if slot in NUMERIC_FIELDS}
            for slot in NUMERIC_FIELDS:
                row.setdefault(slot, 0.0)
            row["campaign"] = (raw.get(mapping["campaign"]) or "").strip() if "campaign" in mapping else ""
            row["channel"] = (raw.get(mapping["channel"]) or "").strip() if "channel" in mapping else ""
            row["date"] = parse_date(raw.get(mapping["date"])) if "date" in mapping else None
            if any(row[f] for f in NUMERIC_FIELDS):
                rows.append(row)

    if not rows:
        raise InputError(f"В файле {path} нет строк с ненулевыми показателями.")
    return rows, mapping


# --------------------------------------------------------------------------- #
# Метрики
# --------------------------------------------------------------------------- #


def _div(numerator: float, denominator: float) -> Optional[float]:
    """Деление, где ноль в знаменателе означает «метрика не определена»."""
    return numerator / denominator if denominator else None


@dataclass
class Metrics:
    """Сырые показатели одного среза + производные KPI."""

    label: str = ""
    impressions: float = 0.0
    clicks: float = 0.0
    cost: float = 0.0
    conversions: float = 0.0
    revenue: float = 0.0
    rows: int = 0

    def add(self, row: dict) -> None:
        self.impressions += row["impressions"]
        self.clicks += row["clicks"]
        self.cost += row["cost"]
        self.conversions += row["conversions"]
        self.revenue += row["revenue"]
        self.rows += 1

    # --- производные -------------------------------------------------------
    @property
    def ctr(self) -> Optional[float]:
        return _div(self.clicks, self.impressions)

    @property
    def cpc(self) -> Optional[float]:
        return _div(self.cost, self.clicks)

    @property
    def cpm(self) -> Optional[float]:
        return _div(self.cost * 1000, self.impressions)

    @property
    def cvr(self) -> Optional[float]:
        return _div(self.conversions, self.clicks)

    @property
    def cpa(self) -> Optional[float]:
        return _div(self.cost, self.conversions)

    @property
    def aov(self) -> Optional[float]:
        return _div(self.revenue, self.conversions)

    @property
    def roas(self) -> Optional[float]:
        return _div(self.revenue, self.cost)

    @property
    def drr(self) -> Optional[float]:
        """ДРР — доля рекламных расходов в доходе."""
        return _div(self.cost, self.revenue)

    def gross_profit(self, margin: float) -> float:
        """Валовая прибыль после рекламы: доход × маржинальность − расход."""
        return self.revenue * margin - self.cost

    def romi(self, margin: float) -> Optional[float]:
        return _div(self.gross_profit(margin), self.cost)


def aggregate(rows: Iterable[dict], key: str) -> "OrderedDict[str, Metrics]":
    """Свод по значению колонки, отсортированный по расходу вниз."""
    buckets: Dict[str, Metrics] = {}
    for row in rows:
        name = row.get(key) or "(без значения)"
        buckets.setdefault(name, Metrics(label=name)).add(row)
    return OrderedDict(sorted(buckets.items(), key=lambda kv: kv[1].cost, reverse=True))


def daily_series(rows: Sequence[dict]) -> List[Metrics]:
    """Метрики по дням, по возрастанию даты. Пустой список, если дат нет."""
    dated = [r for r in rows if r.get("date")]
    if not dated:
        return []
    by_day: Dict[str, Metrics] = {}
    for row in dated:
        key = row["date"].strftime("%Y-%m-%d")
        by_day.setdefault(key, Metrics(label=key)).add(row)
    return [by_day[k] for k in sorted(by_day)]


def split_halves(days: Sequence[Metrics]) -> Tuple[Optional[Metrics], Optional[Metrics]]:
    """Первая и вторая половина периода — для сравнения динамики."""
    if len(days) < 4:
        return None, None
    midpoint = len(days) // 2
    first, second = Metrics(label="первая половина"), Metrics(label="вторая половина")
    for chunk, target in ((days[:midpoint], first), (days[midpoint:], second)):
        for day in chunk:
            target.add(
                {
                    "impressions": day.impressions,
                    "clicks": day.clicks,
                    "cost": day.cost,
                    "conversions": day.conversions,
                    "revenue": day.revenue,
                }
            )
    return first, second


# --------------------------------------------------------------------------- #
# Выводы
# --------------------------------------------------------------------------- #


@dataclass
class Finding:
    severity: str  # critical | warning | good | info
    title: str
    detail: str
    #: 0 — заголовочный вывод, всегда первым; остальные сортируются по важности.
    order: int = 1


SEVERITY_ICON = {"critical": "✕", "warning": "!", "good": "✓", "info": "i"}
SEVERITY_WORD = {"critical": "Критично", "warning": "Внимание", "good": "Хорошо", "info": "Справка"}
SEVERITY_RANK = {"critical": 0, "warning": 1, "good": 2, "info": 3}


def build_findings(
    total: Metrics,
    by_campaign: "OrderedDict[str, Metrics]",
    halves: Tuple[Optional[Metrics], Optional[Metrics]],
    target_roas: float,
    breakeven_roas: float,
    margin: float,
    cur: str,
    has_revenue: bool = True,
) -> List[Finding]:
    findings: List[Finding] = []
    money = lambda v: fmt_money(v, cur)

    # Без колонки дохода судить об окупаемости нельзя: отсутствие данных —
    # это не нулевой доход. Считаем только стоимость трафика и конверсий.
    if not has_revenue:
        findings.append(
            Finding(
                "info",
                "В выгрузке нет дохода — окупаемость не считается",
                "ROAS, ДРР и прибыль требуют колонки дохода (`revenue`, `conv. value`, `Доход`). "
                f"Пока сравниваем кампании по стоимости результата: CPA {money(total.cpa)}, "
                f"CPC {fmt_money(total.cpc, cur, 2)}, CR {fmt_pct(total.cvr, 2)}.",
                order=0,
            )
        )
        if total.cpa:
            expensive = [
                m for m in by_campaign.values() if m.cpa is not None and m.cpa > total.cpa * 1.5 and m.cost > 0
            ]
            if expensive:
                names = ", ".join(
                    f"«{m.label}» ({money(m.cpa)})" for m in sorted(expensive, key=lambda m: -(m.cpa or 0))[:5]
                )
                findings.append(
                    Finding(
                        "warning",
                        f"CPA в полтора раза выше среднего по аккаунту ({money(total.cpa)})",
                        f"{names}. Без дохода нельзя сказать, убыточны ли они, — сверьте с ценностью лида "
                        "по каждой кампании, прежде чем резать.",
                    )
                )
        no_conv = [m for m in by_campaign.values() if m.conversions == 0 and m.cost > 0]
        if no_conv:
            names = ", ".join(f"«{m.label}» ({money(m.cost)})" for m in sorted(no_conv, key=lambda m: -m.cost)[:5])
            findings.append(
                Finding("critical", "Расход без единой конверсии", f"{names}. Проверьте, что цели вообще передаются."),
            )

    # 1. Заголовочный вывод: что случилось с деньгами за период.
    if has_revenue and total.roas is not None:
        profit = total.gross_profit(margin)
        verdict = (
            f"ROAS {fmt_ratio(total.roas)} при точке безубыточности {fmt_ratio(breakeven_roas)}. "
            f"Валовая прибыль после рекламы: {money(profit)}."
        )
        if total.roas >= target_roas:
            findings.append(Finding("good", "Итог периода: план по ROAS выполнен", verdict, order=0))
        elif total.roas >= breakeven_roas:
            findings.append(
                Finding(
                    "warning",
                    "Итог периода: окупаемость есть, плана нет",
                    verdict + f" Цель — {fmt_ratio(target_roas)}.",
                    order=0,
                )
            )
        else:
            findings.append(Finding("critical", "Итог периода: реклама не окупается", verdict, order=0))

    # Кампании ниже безубыточности делятся надвое: те, что рядом с ней, —
    # предмет оптимизации, а не отключения.
    below = (
        [m for m in by_campaign.values() if m.roas is not None and m.roas < breakeven_roas and m.cost > 0]
        if has_revenue
        else []
    )
    deep_losers = [m for m in below if (m.roas or 0) < breakeven_roas * 0.85]
    marginal = [m for m in below if m not in deep_losers]

    # 2. Явно убыточные кампании — прямые деньги на столе.
    if deep_losers:
        wasted = sum(m.cost for m in deep_losers)
        lost = -sum(m.gross_profit(margin) for m in deep_losers)
        share = wasted / total.cost if total.cost else 0
        worst = min(deep_losers, key=lambda m: m.roas or 0)
        names = ", ".join(
            f"«{m.label}» (ROAS {fmt_ratio(m.roas)}, {money(m.cost)})"
            for m in sorted(deep_losers, key=lambda m: m.gross_profit(margin))
        )
        findings.append(
            Finding(
                "critical",
                f"{len(deep_losers)} кампан{plural(len(deep_losers), 'ия', 'ии', 'ий')} "
                f"{plural(len(deep_losers), 'съедает', 'съедают', 'съедают')} бюджет впустую",
                f"{names}. Суммарно {money(wasted)} — {fmt_pct(share)} бюджета — и минус {money(lost)} "
                f"валовой прибыли. Начинать с «{worst.label}»: отключить или пересобрать таргетинг и креативы.",
            )
        )

    # 3. Чуть ниже безубыточности — вопрос настройки.
    if marginal:
        names = ", ".join(f"«{m.label}» ({fmt_ratio(m.roas)})" for m in sorted(marginal, key=lambda m: -m.cost))
        findings.append(
            Finding(
                "warning",
                f"У точки безубыточности {fmt_ratio(breakeven_roas)}, но чуть ниже",
                f"{names}. Разрыв небольшой — отключать не нужно: сначала ставки, минус-слова, "
                "чистка неэффективных площадок и посадочные.",
            )
        )

    # 4. Недотягивают до цели, но в плюсе.
    laggards = (
        [
            m
            for m in by_campaign.values()
            if m.roas is not None and breakeven_roas <= m.roas < target_roas and m.cost > 0
        ]
        if has_revenue
        else []
    )
    if laggards:
        names = ", ".join(f"«{m.label}» ({fmt_ratio(m.roas)})" for m in sorted(laggards, key=lambda m: -m.cost)[:5])
        findings.append(
            Finding(
                "warning",
                f"Окупаются, но ниже цели {fmt_ratio(target_roas)}",
                f"{names}. Деньги не теряются, но и план не делают — сюда идут итерации, а не бюджет.",
            )
        )

    # 5. Лидеры, которым не хватает бюджета.
    leaders = (
        [m for m in by_campaign.values() if m.roas is not None and m.roas >= target_roas and m.cost > 0]
        if has_revenue
        else []
    )
    if leaders and total.cost:
        top = max(leaders, key=lambda m: m.roas or 0)
        top_share = top.cost / total.cost
        if top_share < 0.35:
            findings.append(
                Finding(
                    "good",
                    f"«{top.label}» — лучшая экономика при {fmt_pct(top_share)} бюджета",
                    f"ROAS {fmt_ratio(top.roas)}"
                    + (f", CPA {money(top.cpa)}" if top.cpa else "")
                    + f" против {fmt_ratio(total.roas)} и {money(total.cpa)} по аккаунту. "
                    "Ближайший источник роста — увеличить долю бюджета здесь, шагами по 15–20 % с проверкой факта.",
                )
            )

    # 6. Сколько стоит просто убрать убыточное — без допущений о переносе бюджета.
    if deep_losers:
        recovered = -sum(m.gross_profit(margin) for m in deep_losers)
        new_profit = total.gross_profit(margin) + recovered
        findings.append(
            Finding(
                "info",
                f"Отключение убыточных кампаний даёт +{money(recovered)} валовой прибыли",
                f"Прибыль периода выросла бы с {money(total.gross_profit(margin))} до {money(new_profit)} "
                "без единого дополнительного рубля в рекламу. Оценка верна, если конверсии этих кампаний "
                "не перетекут в оставшиеся, — проверьте пересечение аудиторий и брендовый спрос перед отключением.",
            )
        )

    # 6. Динамика внутри периода.
    first, second = halves
    if has_revenue and first and second and first.roas and second.roas:
        change = second.roas / first.roas - 1
        if abs(change) >= 0.10:
            worsened = change < 0
            findings.append(
                Finding(
                    "warning" if worsened else "good",
                    f"ROAS {'упал' if worsened else 'вырос'} на {fmt_pct(abs(change))} внутри периода",
                    f"Первая половина — {fmt_ratio(first.roas)}, вторая — {fmt_ratio(second.roas)}. "
                    + (
                        "Проверьте выгорание креативов, рост ставок в аукционе и сезонность."
                        if worsened
                        else "Найдите, что именно сработало, и закрепите."
                    ),
                )
            )

    # 7. Кампании с проваленной конверсией при живом трафике.
    if total.cvr:
        weak = [
            m
            for m in by_campaign.values()
            if m.cvr is not None and m.clicks >= 200 and m.cvr < total.cvr * 0.5
        ]
        if weak:
            names = ", ".join(f"«{m.label}» (CR {fmt_pct(m.cvr)})" for m in sorted(weak, key=lambda m: -m.clicks)[:5])
            findings.append(
                Finding(
                    "warning",
                    "Трафик идёт, а конверсии нет",
                    f"{names} против {fmt_pct(total.cvr)} в среднем. Обычно это нерелевантная аудитория "
                    "или посадочная не под запрос, а не ставки.",
                )
            )

    # 8. Концентрация бюджета.
    if total.cost and by_campaign:
        biggest = next(iter(by_campaign.values()))
        share = biggest.cost / total.cost
        if share >= 0.5:
            findings.append(
                Finding(
                    "info",
                    f"{fmt_pct(share)} бюджета в одной кампании",
                    f"«{biggest.label}» определяет весь результат аккаунта. Любой её сбой сразу бьёт по общим цифрам.",
                )
            )

    findings.sort(key=lambda f: (f.order, SEVERITY_RANK[f.severity]))
    return findings


# --------------------------------------------------------------------------- #
# Форматирование
# --------------------------------------------------------------------------- #

NBSP = " "


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    tail = n % 10
    if tail == 1:
        return one
    if 2 <= tail <= 4:
        return few
    return many


def fmt_int(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{value:,.0f}".replace(",", NBSP)


def fmt_money(value: Optional[float], cur: str = "₽", decimals: int = 0) -> str:
    if value is None:
        return "—"
    sign = "−" if value < 0 else ""
    body = f"{abs(value):,.{decimals}f}".replace(",", NBSP).replace(".", ",")
    return f"{sign}{body}{NBSP}{cur}"


def fmt_money_compact(value: Optional[float], cur: str = "₽") -> str:
    """4,3 млн ₽ / 812 тыс. ₽ — для крупных плиток."""
    if value is None:
        return "—"
    sign = "−" if value < 0 else ""
    a = abs(value)
    if a >= 1_000_000:
        return f"{sign}{a / 1_000_000:,.1f}".replace(",", NBSP).replace(".", ",") + f"{NBSP}млн{NBSP}{cur}"
    if a >= 10_000:
        return f"{sign}{a / 1000:,.0f}".replace(",", NBSP) + f"{NBSP}тыс.{NBSP}{cur}"
    return fmt_money(value, cur)


def fmt_pct(value: Optional[float], decimals: int = 1) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.{decimals}f}".replace(".", ",") + f"{NBSP}%"


def fmt_ratio(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{value:.2f}".replace(".", ",")


def pct_change(current: Optional[float], previous: Optional[float]) -> Optional[float]:
    if current is None or previous in (None, 0):
        return None
    return current / previous - 1


# --------------------------------------------------------------------------- #
# Markdown-отчёт
# --------------------------------------------------------------------------- #


def render_markdown(ctx: dict) -> str:
    total: Metrics = ctx["total"]
    cur: str = ctx["currency"]
    out: List[str] = []
    add = out.append

    add("# Результаты рекламной кампании")
    add("")
    add(f"**Период:** {ctx['period']}  ")
    add(f"**Источник:** `{ctx['source']}` ({fmt_int(ctx['row_count'])} строк)  ")
    if ctx["has_revenue"]:
        add(
            f"**Точка безубыточности:** ROAS {fmt_ratio(ctx['breakeven_roas'])} "
            f"при маржинальности {fmt_pct(ctx['margin'], 0)}  "
        )
        add(f"**Целевой ROAS:** {fmt_ratio(ctx['target_roas'])}")
    else:
        add("**Доход:** в выгрузке нет — ROAS, ДРР и прибыль не считаются")
    if ctx["note"]:
        add("")
        add(f"> {ctx['note']}")
    add("")

    add("## Итог за период")
    add("")
    add("| Метрика | Значение |")
    add("| --- | --- |")
    money_rows = (
        [
            ("Доход", fmt_money(total.revenue, cur)),
            ("Валовая прибыль после рекламы", fmt_money(total.gross_profit(ctx["margin"]), cur)),
            ("ROAS", fmt_ratio(total.roas)),
            ("ДРР", fmt_pct(total.drr)),
            ("ROMI", fmt_pct(total.romi(ctx["margin"]))),
        ]
        if ctx["has_revenue"]
        else []
    )
    for label, value in (
        [("Расход", fmt_money(total.cost, cur))]
        + money_rows
        + [
            ("Конверсии", fmt_int(total.conversions)),
            ("CPA", fmt_money(total.cpa, cur)),
        ]
        + ([("Средний чек", fmt_money(total.aov, cur))] if ctx["has_revenue"] else [])
        + [
            ("Показы", fmt_int(total.impressions)),
            ("Клики", fmt_int(total.clicks)),
            ("CTR", fmt_pct(total.ctr, 2)),
            ("CPC", fmt_money(total.cpc, cur, 2)),
            ("CPM", fmt_money(total.cpm, cur, 2)),
            ("CR (клик → конверсия)", fmt_pct(total.cvr, 2)),
        ]
    ):
        add(f"| {label} | {value} |")
    add("")

    first, second = ctx["halves"]
    if first and second:
        add("## Динамика: вторая половина периода к первой")
        add("")
        add("| Метрика | Первая половина | Вторая половина | Изменение |")
        add("| --- | --- | --- | --- |")
        revenue_rows = (
            [
                ("Доход", lambda m: m.revenue, lambda v: fmt_money(v, cur)),
                ("ROAS", lambda m: m.roas, fmt_ratio),
            ]
            if ctx["has_revenue"]
            else []
        )
        for label, getter, fmt in (
            [("Расход", lambda m: m.cost, lambda v: fmt_money(v, cur))]
            + revenue_rows
            + [
                ("Конверсии", lambda m: m.conversions, fmt_int),
                ("CPA", lambda m: m.cpa, lambda v: fmt_money(v, cur)),
                ("CTR", lambda m: m.ctr, lambda v: fmt_pct(v, 2)),
            ]
        ):
            a, b = getter(first), getter(second)
            delta = pct_change(b, a)
            arrow = "" if delta is None else ("↑ " if delta > 0 else ("↓ " if delta < 0 else ""))
            add(f"| {label} | {fmt(a)} | {fmt(b)} | {arrow}{fmt_pct(abs(delta)) if delta is not None else '—'} |")
        add("")

    for title, table in (("Кампании", ctx["by_campaign"]), ("Каналы", ctx["by_channel"])):
        if not table or (len(table) == 1 and "(без значения)" in table):
            continue
        add(f"## {title}")
        add("")
        headers = ["Название", "Расход", "Доля бюджета"]
        if ctx["has_revenue"]:
            headers += ["Доход", "ROAS"]
        headers += ["Конверсии", "CPA", "CTR", "CPC"]
        add("| " + " | ".join(headers) + " |")
        add("| --- | " + " | ".join(["---:"] * (len(headers) - 1)) + " |")
        for m in table.values():
            share = m.cost / total.cost if total.cost else None
            cells = [m.label, fmt_money(m.cost, cur), fmt_pct(share)]
            if ctx["has_revenue"]:
                cells += [fmt_money(m.revenue, cur), fmt_ratio(m.roas)]
            cells += [fmt_int(m.conversions), fmt_money(m.cpa, cur), fmt_pct(m.ctr, 2), fmt_money(m.cpc, cur, 2)]
            add("| " + " | ".join(cells) + " |")
        add("")

    add("## Выводы и рекомендации")
    add("")
    for finding in ctx["findings"]:
        add(f"- **{SEVERITY_WORD[finding.severity]}. {finding.title}.** {finding.detail}")
    add("")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# HTML-дашборд
# --------------------------------------------------------------------------- #


def esc(text: object) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


TICKS = 4


def nice_scale(maximum: float, ticks: int = TICKS) -> Tuple[float, float]:
    """Верх шкалы и шаг сетки так, чтобы подписи делений были круглыми числами."""
    if maximum <= 0:
        return float(ticks), 1.0
    raw_step = maximum / ticks
    magnitude = 10 ** math.floor(math.log10(raw_step))
    for multiplier in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        step = multiplier * magnitude
        if raw_step <= step:
            return step * ticks, step
    step = 10 * magnitude
    return step * ticks, step


def rounded_bar_path(x: float, y: float, width: float, height: float, radius: float) -> str:
    """Горизонтальная полоса со скруглённым только правым (значащим) концом."""
    r = max(0.0, min(radius, width, height / 2))
    return (
        f"M{x:.1f},{y:.1f} H{x + width - r:.1f} "
        f"A{r:.1f},{r:.1f} 0 0 1 {x + width:.1f},{y + r:.1f} "
        f"V{y + height - r:.1f} "
        f"A{r:.1f},{r:.1f} 0 0 1 {x + width - r:.1f},{y + height:.1f} "
        f"H{x:.1f} Z"
    )


def render_line_chart(days: Sequence[Metrics], cur: str) -> str:
    """Расход и доход по дням. Две серии, один рубль — одна ось."""
    if len(days) < 2:
        return ""

    width, height = 900, 320
    pad_l, pad_r, pad_t, pad_b = 66, 104, 18, 40
    plot_w, plot_h = width - pad_l - pad_r, height - pad_t - pad_b

    top, step = nice_scale(max(max(d.revenue for d in days), max(d.cost for d in days)))
    x_of = lambda i: pad_l + (plot_w * i / (len(days) - 1))
    y_of = lambda v: pad_t + plot_h - (plot_h * (v / top if top else 0))

    parts: List[str] = [
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="Расход и доход по дням" class="chart-svg" preserveAspectRatio="xMidYMid meet">'
    ]

    # Сетка и подписи оси Y.
    for tick in range(TICKS + 1):
        value = step * tick
        y = y_of(value)
        parts.append(f'<line class="grid" x1="{pad_l}" y1="{y:.1f}" x2="{pad_l + plot_w}" y2="{y:.1f}"/>')
        parts.append(
            f'<text class="tick" x="{pad_l - 10}" y="{y + 4:.1f}" text-anchor="end">'
            f"{esc(fmt_money_compact(value, cur))}</text>"
        )

    # Подписи оси X — примерно шесть засечек.
    stride = max(1, len(days) // 6)
    for i, day in enumerate(days):
        if i % stride and i != len(days) - 1:
            continue
        label = datetime.strptime(day.label, "%Y-%m-%d").strftime("%d.%m")
        parts.append(
            f'<text class="tick" x="{x_of(i):.1f}" y="{pad_t + plot_h + 22}" text-anchor="middle">{label}</text>'
        )
    parts.append(
        f'<line class="axis" x1="{pad_l}" y1="{pad_t + plot_h}" x2="{pad_l + plot_w}" y2="{pad_t + plot_h}"/>'
    )

    # Серии.
    for css_class, getter, name in (
        ("s-cost", lambda d: d.cost, "Расход"),
        ("s-revenue", lambda d: d.revenue, "Доход"),
    ):
        points = " ".join(f"{x_of(i):.1f},{y_of(getter(d)):.1f}" for i, d in enumerate(days))
        parts.append(f'<polyline class="series {css_class}" points="{points}"/>')
        last = getter(days[-1])
        parts.append(
            f'<text class="endpoint {css_class}" x="{pad_l + plot_w + 10}" y="{y_of(last) + 4:.1f}">'
            f"{esc(name)}</text>"
        )

    # Слой наведения.
    parts.append(f'<line class="crosshair" id="lc-cross" x1="0" y1="{pad_t}" x2="0" y2="{pad_t + plot_h}"/>')
    parts.append(f'<circle class="focus-dot s-cost" id="lc-dot-cost" r="4"/>')
    parts.append(f'<circle class="focus-dot s-revenue" id="lc-dot-revenue" r="4"/>')
    parts.append(
        f'<rect id="lc-hit" x="{pad_l}" y="{pad_t}" width="{plot_w}" height="{plot_h}" fill="transparent"/>'
    )
    parts.append("</svg>")

    payload = {
        "padL": pad_l,
        "plotW": plot_w,
        "count": len(days),
        "points": [
            {
                "date": datetime.strptime(d.label, "%Y-%m-%d").strftime("%d.%m.%Y"),
                "x": round(x_of(i), 1),
                "yCost": round(y_of(d.cost), 1),
                "yRevenue": round(y_of(d.revenue), 1),
                "cost": fmt_money(d.cost, cur),
                "revenue": fmt_money(d.revenue, cur),
                "roas": fmt_ratio(d.roas),
                "conversions": fmt_int(d.conversions),
            }
            for i, d in enumerate(days)
        ],
    }
    return (
        '<div class="chart-wrap" id="lc-wrap">'
        + "".join(parts)
        + '<div class="tooltip" id="lc-tip" hidden></div></div>'
        + f'<script id="lc-data" type="application/json">{json.dumps(payload, ensure_ascii=False)}</script>'
    )


def render_ranked_bars(
    by_campaign: "OrderedDict[str, Metrics]",
    value_of,
    fmt_value,
    aria: str,
    cur: str,
    ref_lines: Sequence[Tuple[float, str]] = (),
    bad_below: Optional[float] = None,
    bad_above: Optional[float] = None,
    descending: bool = True,
) -> str:
    """Ранжированные полосы одной метрики по кампаниям.

    Плохие значения красятся статусным цветом и получают знак ✕ — цвет никогда
    не остаётся единственным носителем смысла.
    """
    items = [m for m in by_campaign.values() if value_of(m) is not None]
    if not items:
        return ""
    items.sort(key=lambda m: value_of(m) or 0, reverse=descending)

    def is_bad(m: Metrics) -> bool:
        value = value_of(m) or 0
        return (bad_below is not None and value < bad_below) or (bad_above is not None and value > bad_above)

    row_h, gap = 30, 12
    width = 900
    pad_l, pad_r, pad_t = 200, 64, 26
    plot_w = width - pad_l - pad_r
    height = pad_t + len(items) * (row_h + gap) + 26

    reference_max = max((value for value, _ in ref_lines), default=0) * 1.2
    top, step = nice_scale(max(max(value_of(m) or 0 for m in items), reference_max))
    x_of = lambda v: pad_l + plot_w * (v / top if top else 0)

    parts: List[str] = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{esc(aria)}" '
        f'class="chart-svg" preserveAspectRatio="xMidYMid meet">'
    ]

    for tick in range(TICKS + 1):
        value = step * tick
        x = x_of(value)
        parts.append(f'<line class="grid" x1="{x:.1f}" y1="{pad_t - 8}" x2="{x:.1f}" y2="{height - 26}"/>')
        parts.append(
            f'<text class="tick" x="{x:.1f}" y="{height - 8}" text-anchor="middle">{esc(fmt_value(value))}</text>'
        )

    for index, m in enumerate(items):
        y = pad_t + index * (row_h + gap)
        bad = is_bad(m)
        bar_w = max(2.0, x_of(value_of(m) or 0) - pad_l)
        name = m.label if len(m.label) <= 24 else m.label[:23] + "…"
        parts.append(
            f'<text class="cat" x="{pad_l - 14}" y="{y + row_h / 2 + 4:.1f}" text-anchor="end">{esc(name)}</text>'
        )
        parts.append(
            f'<path class="bar {"bar-loss" if bad else "bar-ok"}" '
            f'd="{rounded_bar_path(pad_l, y, bar_w, row_h, 4)}"><title>'
            f"{esc(m.label)}: {esc(fmt_value(value_of(m)))}, расход {esc(fmt_money(m.cost, cur))}</title></path>"
        )
        parts.append(
            f'<text class="bar-value {"is-loss" if bad else ""}" x="{pad_l + bar_w + 10:.1f}" '
            f'y="{y + row_h / 2 + 4:.1f}">{"✕ " if bad else ""}{esc(fmt_value(value_of(m)))}</text>'
        )

    # Опорные линии (безубыточность, цель, среднее по аккаунту).
    for line_index, (value, caption) in enumerate(ref_lines):
        x = x_of(value)
        modifier = " ref-target" if line_index else ""
        parts.append(f'<line class="ref{modifier}" x1="{x:.1f}" y1="{pad_t - 14}" x2="{x:.1f}" y2="{height - 26}"/>')
        parts.append(f'<text class="ref-label" x="{x + 6:.1f}" y="{pad_t - 18 + line_index * 14}">{esc(caption)}</text>')

    parts.append("</svg>")
    return '<div class="chart-wrap">' + "".join(parts) + "</div>"


def render_kpi_tiles(total: Metrics, halves: Tuple[Optional[Metrics], Optional[Metrics]], ctx: dict) -> str:
    cur = ctx["currency"]
    first, second = halves
    margin = ctx["margin"]

    def delta_badge(getter, higher_is_better: bool = True) -> str:
        if not (first and second):
            return ""
        change = pct_change(getter(second), getter(first))
        if change is None or abs(change) < 0.005:
            return ""
        good = (change > 0) == higher_is_better
        arrow = "↑" if change > 0 else "↓"
        return (
            f'<span class="delta {"is-good" if good else "is-bad"}">{arrow}&nbsp;{esc(fmt_pct(abs(change)))}</span>'
        )

    revenue_tiles = [
        ("Доход", fmt_money_compact(total.revenue, cur), delta_badge(lambda m: m.revenue), ""),
        (
            "ROAS",
            fmt_ratio(total.roas),
            delta_badge(lambda m: m.roas),
            f"безубыточность {fmt_ratio(ctx['breakeven_roas'])}",
        ),
        ("ДРР", fmt_pct(total.drr), "", "доля расхода в доходе"),
        (
            "Валовая прибыль",
            fmt_money_compact(total.gross_profit(margin), cur),
            "",
            f"при маржинальности {fmt_pct(margin, 0)}",
        ),
    ]
    tiles = (
        [("Расход", fmt_money_compact(total.cost, cur), delta_badge(lambda m: m.cost, higher_is_better=False), "")]
        + (revenue_tiles if ctx["has_revenue"] else [])
        + [
            ("Конверсии", fmt_int(total.conversions), delta_badge(lambda m: m.conversions), ""),
            ("CPA", fmt_money(total.cpa, cur), delta_badge(lambda m: m.cpa, higher_is_better=False), ""),
        ]
        + ([("Средний чек", fmt_money(total.aov, cur), "", "")] if ctx["has_revenue"] else [])
        + [
            ("Клики", fmt_int(total.clicks), "", f"CTR {fmt_pct(total.ctr, 2)}"),
            ("CPC", fmt_money(total.cpc, cur, 2), delta_badge(lambda m: m.cpc, higher_is_better=False), ""),
        ]
        + ([] if ctx["has_revenue"] else [("Показы", fmt_int(total.impressions), "", f"CPM {fmt_money(total.cpm, cur, 2)}")])
    )

    cells = []
    for label, value, delta, note in tiles:
        hero_class = "tile-value" + (" is-negative" if value.startswith("−") else "")
        cells.append(
            f'<div class="tile"><div class="tile-label">{esc(label)}</div>'
            f'<div class="{hero_class}">{esc(value)}</div>'
            f'<div class="tile-foot">{delta}{f"""<span class="note">{esc(note)}</span>""" if note else ""}</div></div>'
        )

    caption = ""
    if first and second:
        caption = (
            '<p class="tiles-cap">↑ ↓ — изменение второй половины периода к первой; '
            "цвет показывает, лучше это или хуже для метрики.</p>"
        )
    return '<div class="tiles-block"><div class="tiles">' + "".join(cells) + "</div>" + caption + "</div>"


def render_table(
    table: "OrderedDict[str, Metrics]",
    total: Metrics,
    breakeven: float,
    cur: str,
    first_col: str = "Кампания",
    has_revenue: bool = True,
) -> str:
    """Табличный «двойник» графиков: те же цифры без цветового кодирования."""

    def cells(m: Metrics, share: Optional[float]) -> List[str]:
        loss = has_revenue and m.roas is not None and m.roas < breakeven
        row = [f"<td>{esc(fmt_money(m.cost, cur))}</td>", f"<td>{esc(fmt_pct(share))}</td>"]
        if has_revenue:
            row.append(f"<td>{esc(fmt_money(m.revenue, cur))}</td>")
            row.append(
                f'<td class="{"is-loss" if loss else ""}">{"✕ " if loss else ""}{esc(fmt_ratio(m.roas))}</td>'
            )
        row += [
            f"<td>{esc(fmt_int(m.conversions))}</td>",
            f"<td>{esc(fmt_money(m.cpa, cur))}</td>",
            f"<td>{esc(fmt_int(m.impressions))}</td>",
            f"<td>{esc(fmt_int(m.clicks))}</td>",
            f"<td>{esc(fmt_pct(m.ctr, 2))}</td>",
            f"<td>{esc(fmt_money(m.cpc, cur, 2))}</td>",
            f"<td>{esc(fmt_pct(m.cvr, 2))}</td>",
        ]
        return row

    headers = [first_col, "Расход", "Доля"] + (["Доход", "ROAS"] if has_revenue else [])
    headers += ["Конверсии", "CPA", "Показы", "Клики", "CTR", "CPC", "CR"]
    head = "<thead><tr>" + "".join(f"<th>{esc(h)}</th>" for h in headers) + "</tr></thead>"

    body = []
    for m in table.values():
        share = m.cost / total.cost if total.cost else None
        loss = has_revenue and m.roas is not None and m.roas < breakeven
        row_attr = ' class="row-loss"' if loss else ""
        body.append(
            f'<tr{row_attr}><th scope="row">{esc(m.label)}</th>' + "".join(cells(m, share)) + "</tr>"
        )

    foot = (
        f'<tfoot><tr><th scope="row">Итого</th>'
        + "".join(cells(total, 1.0 if total.cost else None))
        + "</tr></tfoot>"
    )
    return f'<div class="table-scroll"><table>{head}<tbody>{"".join(body)}</tbody>{foot}</table></div>'


def render_findings(findings: Sequence[Finding]) -> str:
    items = []
    for f in findings:
        items.append(
            f'<li class="finding f-{f.severity}">'
            f'<span class="badge" aria-hidden="true">{SEVERITY_ICON[f.severity]}</span>'
            f'<div><p class="finding-title"><span class="sr-word">{SEVERITY_WORD[f.severity]}. </span>'
            f"{esc(f.title)}</p><p class=\"finding-detail\">{esc(f.detail)}</p></div></li>"
        )
    return f'<ul class="findings">{"".join(items)}</ul>'


HTML_STYLE = """
:root {
  color-scheme: light;
  --page: #f9f9f7;  --surface: #fcfcfb;
  --ink: #0b0b0b;   --ink-2: #52514e;  --muted: #898781;
  --grid: #e1e0d9;  --axis: #c3c2b7;   --hairline: rgba(11,11,11,0.10);
  --s-1: #2a78d6;   --s-2: #eb6834;
  --good: #0ca30c;  --good-text: #006300;  --critical: #d03b3b;  --warning: #fab219;
  --loss-bar: #d03b3b;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;
    --page: #0d0d0d; --surface: #1a1a19;
    --ink: #ffffff;  --ink-2: #c3c2b7;  --muted: #898781;
    --grid: #2c2c2a; --axis: #383835;   --hairline: rgba(255,255,255,0.10);
    --s-1: #3987e5;  --s-2: #d95926;
    --good: #0ca30c; --good-text: #0ca30c; --critical: #d03b3b; --warning: #fab219;
    --loss-bar: #e66767;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --page: #0d0d0d; --surface: #1a1a19;
  --ink: #ffffff;  --ink-2: #c3c2b7;  --muted: #898781;
  --grid: #2c2c2a; --axis: #383835;   --hairline: rgba(255,255,255,0.10);
  --s-1: #3987e5;  --s-2: #d95926;
  --good: #0ca30c; --good-text: #0ca30c; --critical: #d03b3b; --warning: #fab219;
  --loss-bar: #e66767;
}

* { box-sizing: border-box; }
body {
  margin: 0; padding: 32px 20px 72px;
  background: var(--page); color: var(--ink);
  font: 15px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif;
  -webkit-font-smoothing: antialiased;
}
.page { max-width: 1080px; margin: 0 auto; }
.sr-word { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }

header.head { margin-bottom: 28px; }
h1 { font-size: 30px; line-height: 1.2; margin: 0 0 10px; letter-spacing: -0.015em; }
.sub { color: var(--ink-2); margin: 0; font-size: 14px; }
.sub b { color: var(--ink); font-weight: 600; }
.note-badge {
  display: inline-block; margin-top: 14px; padding: 6px 12px;
  border: 1px solid var(--hairline); border-radius: 999px;
  background: var(--surface); color: var(--ink-2); font-size: 12.5px;
}

.card {
  background: var(--surface); border: 1px solid var(--hairline);
  border-radius: 14px; padding: 22px 24px; margin-bottom: 20px;
}
.card > h2 { font-size: 17px; margin: 0 0 4px; letter-spacing: -0.01em; }
.card > .cap { color: var(--muted); font-size: 13px; margin: 0 0 18px; }

/* Карточки-плитки, а не ячейки одной сетки: при любом количестве метрик
   не остаётся «сиротской» пустой ячейки в последнем ряду. */
.tiles-block { margin-bottom: 20px; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(178px, 1fr)); gap: 12px; }
.tile { background: var(--surface); border: 1px solid var(--hairline); border-radius: 12px; padding: 15px 17px 13px; }
.tile-label { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; }
.tile-value { font-size: clamp(20px, 2.1vw, 25px); font-weight: 600; margin-top: 6px;
  letter-spacing: -0.02em; white-space: nowrap; }
.tile-value.is-negative { color: var(--critical); }
.tile-foot { margin-top: 7px; min-height: 17px; font-size: 12px; display: flex; flex-wrap: wrap; gap: 2px 8px; align-items: baseline; }
.tiles-cap { color: var(--muted); font-size: 12.5px; margin: 10px 2px 0; }
.delta { font-weight: 600; white-space: nowrap; }
.delta.is-good { color: var(--good-text); }
.delta.is-bad { color: var(--critical); }
.note { color: var(--muted); font-weight: 400; }

.chart-wrap { position: relative; width: 100%; }
.chart-svg { width: 100%; height: auto; display: block; overflow: visible; }
.grid { stroke: var(--grid); stroke-width: 1; }
.axis { stroke: var(--axis); stroke-width: 1; }
.tick { fill: var(--muted); font-size: 11.5px; font-variant-numeric: tabular-nums; }
.cat  { fill: var(--ink-2); font-size: 13px; }
.series { fill: none; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
.s-cost   { stroke: var(--s-2); }
.s-revenue{ stroke: var(--s-1); }
.endpoint { font-size: 12.5px; font-weight: 600; }
text.endpoint.s-cost    { fill: var(--s-2); stroke: none; }
text.endpoint.s-revenue { fill: var(--s-1); stroke: none; }
circle.focus-dot { opacity: 0; stroke: var(--surface); stroke-width: 2; }
circle.focus-dot.s-cost    { fill: var(--s-2); }
circle.focus-dot.s-revenue { fill: var(--s-1); }
.crosshair { stroke: var(--axis); stroke-width: 1; opacity: 0; }
.is-hovering circle.focus-dot, .is-hovering .crosshair { opacity: 1; }

.bar-ok   { fill: var(--s-1); }
.bar-loss { fill: var(--loss-bar); }
.bar-value { font-size: 13px; font-weight: 600; fill: var(--ink-2); font-variant-numeric: tabular-nums; }
.bar-value.is-loss { fill: var(--critical); }
.ref { stroke: var(--ink-2); stroke-width: 1; }
.ref-target { stroke: var(--muted); }
.ref-label { fill: var(--muted); font-size: 11.5px; }
.legend { display: flex; gap: 18px; margin: 14px 0 0; padding: 0; list-style: none; font-size: 13px; color: var(--ink-2); }
.legend li { display: flex; align-items: center; gap: 7px; }
.swatch { width: 14px; height: 3px; border-radius: 2px; display: inline-block; }

.tooltip {
  position: absolute; pointer-events: none; z-index: 5; min-width: 168px;
  background: var(--surface); border: 1px solid var(--hairline); border-radius: 10px;
  padding: 10px 12px; font-size: 12.5px; color: var(--ink);
  box-shadow: 0 6px 24px rgba(0,0,0,0.14); transform: translate(-50%, -100%);
}
.tooltip[hidden] { display: none; }
.tooltip .tt-date { font-weight: 600; margin-bottom: 6px; }
.tooltip .tt-row { display: flex; justify-content: space-between; gap: 16px; font-variant-numeric: tabular-nums; }
.tooltip .tt-row span:first-child { color: var(--ink-2); }

.table-scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: 13px; font-variant-numeric: tabular-nums; }
th, td { padding: 8px 9px; text-align: right; white-space: nowrap; border-bottom: 1px solid var(--hairline); }
thead th { color: var(--muted); font-weight: 500; font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.04em; }
tbody th, tfoot th { text-align: left; font-weight: 500; }
tbody tr:hover td, tbody tr:hover th { background: color-mix(in srgb, var(--ink) 4%, transparent); }
tfoot th, tfoot td { font-weight: 600; border-bottom: none; border-top: 1px solid var(--axis); }
td.is-loss { color: var(--critical); font-weight: 600; }
tr.row-loss th[scope="row"] { color: var(--critical); }

.findings { list-style: none; margin: 0; padding: 0; display: grid; gap: 14px; }
.finding { display: flex; gap: 12px; align-items: flex-start; }
.badge {
  flex: none; width: 22px; height: 22px; border-radius: 50%; margin-top: 1px;
  display: grid; place-items: center; font-size: 12px; font-weight: 700; color: #fff;
}
.f-critical .badge { background: var(--critical); }
.f-warning  .badge { background: var(--warning); color: #3a2a00; }
.f-good     .badge { background: var(--good); }
.f-info     .badge { background: var(--muted); }
.finding-title { margin: 0 0 3px; font-weight: 600; }
.finding-detail { margin: 0; color: var(--ink-2); font-size: 13.5px; }

footer.foot { color: var(--muted); font-size: 12.5px; margin-top: 28px; }
@media (max-width: 640px) {
  h1 { font-size: 24px; }
  .card { padding: 18px 16px; }
}
"""

HTML_SCRIPT = """
(function () {
  var el = document.getElementById('lc-data');
  if (!el) return;
  var data = JSON.parse(el.textContent);
  var wrap = document.getElementById('lc-wrap');
  var hit = document.getElementById('lc-hit');
  var svg = wrap.querySelector('svg');
  var cross = document.getElementById('lc-cross');
  var dotCost = document.getElementById('lc-dot-cost');
  var dotRev = document.getElementById('lc-dot-revenue');
  var tip = document.getElementById('lc-tip');
  var vbWidth = svg.viewBox.baseVal.width;
  var vbHeight = svg.viewBox.baseVal.height;

  function show(index) {
    var p = data.points[index];
    if (!p) return;
    wrap.classList.add('is-hovering');
    cross.setAttribute('x1', p.x); cross.setAttribute('x2', p.x);
    dotCost.setAttribute('cx', p.x); dotCost.setAttribute('cy', p.yCost);
    dotRev.setAttribute('cx', p.x); dotRev.setAttribute('cy', p.yRevenue);
    tip.innerHTML =
      '<div class="tt-date">' + p.date + '</div>' +
      '<div class="tt-row"><span>Расход</span><span>' + p.cost + '</span></div>' +
      '<div class="tt-row"><span>Доход</span><span>' + p.revenue + '</span></div>' +
      '<div class="tt-row"><span>ROAS</span><span>' + p.roas + '</span></div>' +
      '<div class="tt-row"><span>Конверсии</span><span>' + p.conversions + '</span></div>';
    tip.hidden = false;
    var box = svg.getBoundingClientRect();
    var scaleX = box.width / vbWidth;
    var top = Math.min(p.yCost, p.yRevenue) * (box.height / vbHeight);
    tip.style.left = (p.x * scaleX) + 'px';
    tip.style.top = Math.max(top - 14, 8) + 'px';
  }

  function hide() {
    wrap.classList.remove('is-hovering');
    tip.hidden = true;
  }

  function indexFromClientX(clientX) {
    var box = svg.getBoundingClientRect();
    var xInView = (clientX - box.left) * (vbWidth / box.width);
    var ratio = (xInView - data.padL) / data.plotW;
    var i = Math.round(ratio * (data.count - 1));
    return Math.max(0, Math.min(data.count - 1, i));
  }

  hit.addEventListener('mousemove', function (e) { show(indexFromClientX(e.clientX)); });
  hit.addEventListener('mouseleave', hide);
  hit.addEventListener('touchstart', function (e) { show(indexFromClientX(e.touches[0].clientX)); }, { passive: true });
  hit.addEventListener('touchmove', function (e) { show(indexFromClientX(e.touches[0].clientX)); }, { passive: true });
  hit.addEventListener('touchend', hide);
})();
"""


def render_html(ctx: dict) -> str:
    total: Metrics = ctx["total"]
    cur: str = ctx["currency"]
    days: List[Metrics] = ctx["days"]

    line_block = ""
    if len(days) >= 2:
        line_block = (
            '<section class="card"><h2>Расход и доход по дням</h2>'
            '<p class="cap">Обе метрики в одной валюте — одна шкала. Наведите курсор, чтобы увидеть день целиком.</p>'
            + render_line_chart(days, cur)
            + '<ul class="legend">'
            '<li><span class="swatch" style="background:var(--s-2)"></span>Расход</li>'
            '<li><span class="swatch" style="background:var(--s-1)"></span>Доход</li></ul>'
            "</section>"
        )

    bars_block = ""
    if len(ctx["by_campaign"]) > 1 and ctx["has_revenue"]:
        breakeven, target = ctx["breakeven_roas"], ctx["target_roas"]
        refs = [(breakeven, f"безубыточность {fmt_ratio(breakeven)}")]
        if abs(target - breakeven) > 0.01:
            refs.append((target, f"цель {fmt_ratio(target)}"))
        bars_block = (
            '<section class="card"><h2>ROAS по кампаниям</h2>'
            f'<p class="cap">Красным (✕) — кампании ниже точки безубыточности {esc(fmt_ratio(breakeven))}: '
            "каждый вложенный рубль возвращается неполностью.</p>"
            + render_ranked_bars(
                ctx["by_campaign"],
                value_of=lambda m: m.roas,
                fmt_value=fmt_ratio,
                aria="ROAS по кампаниям",
                cur=cur,
                ref_lines=refs,
                bad_below=breakeven,
            )
            + "</section>"
        )
    elif len(ctx["by_campaign"]) > 1 and total.cpa:
        # Без дохода сравнивать кампании можно только по стоимости результата.
        bars_block = (
            '<section class="card"><h2>CPA по кампаниям</h2>'
            f'<p class="cap">Дохода в выгрузке нет, поэтому ранжируем по цене конверсии — чем короче полоса, '
            f"тем дешевле результат. Красным (✕) — дороже полутора средних по аккаунту.</p>"
            + render_ranked_bars(
                ctx["by_campaign"],
                value_of=lambda m: m.cpa,
                fmt_value=lambda v: fmt_money(v, cur),
                aria="CPA по кампаниям",
                cur=cur,
                ref_lines=[(total.cpa, f"средний CPA {fmt_money(total.cpa, cur)}")],
                bad_above=total.cpa * 1.5,
                descending=False,
            )
            + "</section>"
        )

    channels = ctx["by_channel"]
    channel_block = ""
    if len(channels) > 1:
        channel_block = (
            '<section class="card"><h2>Разбивка по каналам</h2>'
            '<p class="cap">Тот же период, срез по площадкам.</p>'
            + render_table(
                channels, total, ctx["breakeven_roas"], cur, first_col="Канал", has_revenue=ctx["has_revenue"]
            )
            + "</section>"
        )

    note_block = f'<div class="note-badge">{esc(ctx["note"])}</div>' if ctx["note"] else ""

    if ctx["has_revenue"]:
        economics = (
            f"Точка безубыточности: <b>ROAS {esc(fmt_ratio(ctx['breakeven_roas']))}</b> "
            f"(маржинальность {esc(fmt_pct(ctx['margin'], 0))}) · "
            f"Цель: <b>ROAS {esc(fmt_ratio(ctx['target_roas']))}</b>"
        )
    else:
        economics = "Дохода в выгрузке нет — <b>ROAS, ДРР и прибыль не считаются</b>"

    glossary = (
        "ROAS = доход / расход; ДРР = расход / доход; валовая прибыль = доход × маржинальность − расход."
        if ctx["has_revenue"]
        else "CPA = расход / конверсии; CPC = расход / клики; CR = конверсии / клики."
    )

    # Период в заголовке вкладки: отчётов обычно много, и различать их
    # по датам удобнее, чем по одинаковому названию.
    days_span = ""
    if days:
        first_day = datetime.strptime(days[0].label, "%Y-%m-%d").strftime("%d.%m")
        last_day = datetime.strptime(days[-1].label, "%Y-%m-%d").strftime("%d.%m.%Y")
        days_span = f", {first_day} — {last_day}"

    return f"""<meta charset="utf-8">
<title>Результаты кампаний{esc(days_span)}</title>
<style>{HTML_STYLE}</style>
<div class="page">
<header class="head">
  <h1>Результаты рекламной кампании</h1>
  <p class="sub">Период: <b>{esc(ctx['period'])}</b> · Источник: <b>{esc(ctx['source'])}</b> · {economics}</p>
  {note_block}
</header>

{render_kpi_tiles(total, ctx['halves'], ctx)}

<section class="card">
  <h2>Выводы и рекомендации</h2>
  <p class="cap">Сформированы правилами по фактическим цифрам таблицы ниже — проверьте на своих данных перед решением.</p>
  {render_findings(ctx['findings'])}
</section>

{line_block}
{bars_block}

<section class="card">
  <h2>Разбивка по кампаниям</h2>
  <p class="cap">Полные значения всех метрик — то же, что на графиках, но числами.</p>
  {render_table(ctx['by_campaign'], total, ctx['breakeven_roas'], cur, has_revenue=ctx['has_revenue'])}
</section>

{channel_block}

<footer class="foot">
  Отчёт собран скриптом <code>campaign-analytics/analyze_campaign.py</code> из файла
  <code>{esc(ctx['source'])}</code> ({esc(fmt_int(ctx['row_count']))} строк). {glossary}
</footer>
</div>
<script>{HTML_SCRIPT}</script>
"""


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_context(rows: List[dict], args: argparse.Namespace, source: str) -> dict:
    total = Metrics(label="Итого")
    for row in rows:
        total.add(row)

    days = daily_series(rows)
    period = "не указан в данных"
    if days:
        start = datetime.strptime(days[0].label, "%Y-%m-%d").strftime("%d.%m.%Y")
        end = datetime.strptime(days[-1].label, "%Y-%m-%d").strftime("%d.%m.%Y")
        period = f"{start} — {end} ({len(days)} дн.)"

    margin = args.margin
    breakeven = 1 / margin if margin else 1.0
    target = args.target_roas if args.target_roas is not None else breakeven

    by_campaign = aggregate(rows, "campaign")
    by_channel = aggregate(rows, "channel")
    halves = split_halves(days)
    has_revenue = total.revenue > 0

    return {
        "has_revenue": has_revenue,
        "total": total,
        "days": days,
        "halves": halves,
        "by_campaign": by_campaign,
        "by_channel": by_channel,
        "period": period,
        "source": source,
        "row_count": len(rows),
        "currency": args.currency,
        "margin": margin,
        "breakeven_roas": breakeven,
        "target_roas": target,
        "note": args.note,
        "findings": build_findings(
            total, by_campaign, halves, target, breakeven, margin, args.currency, has_revenue
        ),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Считает результаты рекламной кампании из CSV и собирает отчёты (Markdown + HTML).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--input", "-i", required=True, type=Path, help="CSV-выгрузка по кампаниям")
    parser.add_argument("--outdir", "-o", type=Path, default=Path("reports"), help="куда класть отчёты")
    parser.add_argument("--currency", default="₽", help="символ валюты (по умолчанию ₽)")
    parser.add_argument(
        "--margin",
        type=float,
        default=1.0,
        help="маржинальность как доля дохода: 0.45 = 45%%. Задаёт точку безубыточности ROAS = 1/маржа. "
        "По умолчанию 1.0 — считаем по выручке, безубыточность ROAS 1,0",
    )
    parser.add_argument("--target-roas", type=float, default=None, help="плановый ROAS (по умолчанию — безубыточность)")
    parser.add_argument("--note", default="", help="пометка в шапке отчёта, например «демо-данные»")
    args = parser.parse_args(argv)

    if not 0 < args.margin <= 1:
        parser.error("--margin должен быть в диапазоне (0; 1]")

    try:
        rows, mapping = load_rows(args.input)
    except (InputError, OSError, UnicodeDecodeError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1

    missing = [slot for slot in FIELD_ALIASES if slot not in mapping]
    if missing:
        print(f"Замечание: колонки не найдены и считаются пустыми — {', '.join(missing)}", file=sys.stderr)

    ctx = build_context(rows, args, str(args.input))

    args.outdir.mkdir(parents=True, exist_ok=True)
    md_path = args.outdir / "campaign_report.md"
    html_path = args.outdir / "campaign_report.html"
    md_path.write_text(render_markdown(ctx), encoding="utf-8")
    html_path.write_text(render_html(ctx), encoding="utf-8")

    total: Metrics = ctx["total"]
    print(f"Период: {ctx['period']}")
    summary = [f"Расход {fmt_money(total.cost, args.currency)}"]
    if ctx["has_revenue"]:
        summary += [f"доход {fmt_money(total.revenue, args.currency)}", f"ROAS {fmt_ratio(total.roas)}"]
    summary += [f"конверсии {fmt_int(total.conversions)}", f"CPA {fmt_money(total.cpa, args.currency)}"]
    print(" · ".join(summary))
    for finding in ctx["findings"][:3]:
        print(f"  [{SEVERITY_WORD[finding.severity]}] {finding.title}")
    print(f"Отчёты: {md_path} · {html_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
