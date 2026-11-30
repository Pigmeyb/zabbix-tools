"""Уровни серьёзности Zabbix и оформление отчёта о проблемах."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

# Индекс в кортежах — код серьёзности Zabbix (0–5).
SEVERITY_KEYS = ("not_classified", "information", "warning", "average", "high", "disaster")
SEVERITY_NAMES = ("Не классифицировано", "Информация", "Предупреждение", "Средняя", "Высокая", "Катастрофическая")
SEVERITY_EMOJI = ("⚪", "🔵", "🟡", "🟠", "🔴", "💀")

# Допустимые написания фильтра severities (в нижнем регистре) → код.
_SEVERITY_ALIASES = {
    **{key: code for code, key in enumerate(SEVERITY_KEYS)},
    "не классифицировано": 0,
    "информация": 1,
    "предупреждение": 2,
    "средняя": 3,
    "высокая": 4,
    "катастрофическая": 5,
}

_HOST_SUMMARY_LIMIT = 15


def plural(count: int, one: str, few: str, many: str) -> str:
    """Число с существительным в нужной форме: «1 проблема», «2 проблемы», «5 проблем»."""
    number = abs(int(count)) % 100
    if 10 < number < 20:
        return f"{count} {many}"
    tail = number % 10
    if tail == 1:
        return f"{count} {one}"
    if 1 < tail < 5:
        return f"{count} {few}"
    return f"{count} {many}"


def parse_severities(value: Any) -> list[int]:
    """«high, disaster» → коды серьёзности по убыванию.

    Кроме имён Zabbix принимаются цифры 0–5 и русские названия уровней.
    Неизвестное значение — ошибка: молча игнорировать фильтр нельзя, иначе отчёт
    выглядит полным, хотя на самом деле фильтр не применён.
    """
    text = "" if value is None else str(value).strip()
    if not text:
        return []
    codes: set[int] = set()
    unknown: list[str] = []
    for part in re.split(r"[,;\s|]+", text):
        part = part.strip("[]'\"").lower()
        if not part:
            continue
        if part in _SEVERITY_ALIASES:
            codes.add(_SEVERITY_ALIASES[part])
        elif part.isdigit() and int(part) < len(SEVERITY_KEYS):
            codes.add(int(part))
        else:
            unknown.append(part)
    if unknown:
        raise ValueError(
            f"Неизвестные уровни серьёзности: {', '.join(unknown)}. "
            "Допустимы: not_classified, information, warning, average, high, disaster."
        )
    return sorted(codes, reverse=True)


def _count_by(items: list[dict], key: Callable[[dict], Any]) -> dict:
    counts: dict[Any, int] = {}
    for item in items:
        counts[key(item)] = counts.get(key(item), 0) + 1
    return counts


def _grouped(items: list[dict], group_by: str) -> list[tuple[str, list[dict]]]:
    """Разбивает проблемы по хостам или серьёзности, сохраняя порядок следования."""
    groups: dict[Any, list[dict]] = {}
    for item in items:
        group_key = item["host"] if group_by == "host" else item["severity"]
        groups.setdefault(group_key, []).append(item)
    if group_by == "severity":
        return [(f"{SEVERITY_EMOJI[code]} {SEVERITY_NAMES[code]}", groups[code]) for code in sorted(groups, reverse=True)]
    return [(f"🖥️ {host}", groups[host]) for host in groups]


def _problem_lines(index: int, item: dict, *, show_host: bool, historical: bool) -> list[str]:
    lines = [
        f"{index}. {SEVERITY_EMOJI[item['severity']]} **[{SEVERITY_NAMES[item['severity']]}]** {item['name']}"
    ]
    if show_host:
        lines.append(f"   • Хост: {item['host']}")
    if item.get("groups"):
        lines.append(f"   • Группы: {item['groups']}")
    started = f"   • Время начала: {item['started_at']}"
    if item["acknowledged"]:
        started += " (подтверждено)"
    if item["suppressed"]:
        started += " ⏸ подавлено обслуживанием"
    lines.append(started)
    if item["opdata"]:
        lines.append(f"   • Оперативные данные: {item['opdata']}")
    if item["resolved_at"] is None:
        lines.append(f"   • Длится: {item['duration']}")
    else:
        lines.append(f"   • Длительность: {item['duration']}")
        if historical:
            lines.append(f"   • Статус: ✅ Решена: {item['resolved_at']}")
    if item["ack_message"]:
        lines.append(f"   • Комментарий: {item['ack_message']}")
    return lines


def render_report(
    items: list[dict],
    *,
    scope_title: str,
    period_title: str,
    historical: bool,
    group_by: str,
    total: int,
    limit: int,
    timezone: str,
    filtered_disabled: int = 0,
) -> str:
    """Текстовый отчёт (markdown): заголовок, сводки и список проблем с группировкой."""
    shown = len(items)
    incomplete = total > shown
    found = f"найдено: {plural(total, 'проблема', 'проблемы', 'проблем')}"
    if incomplete:
        found += f", показано: {shown} самых серьёзных (limit={limit})"
    lines = [f"🔎 Проблемы {scope_title} {period_title}: {found}. Часовой пояс: {timezone}."]
    if filtered_disabled:
        lines.append(f"🚫 Скрыто по отключённым триггерам/хостам: {filtered_disabled} — в статистике не учтены.")
    if incomplete:
        lines += [
            "",
            f"⚠️ Отчёт неполный: за пределами limit осталось {total - shown} менее серьёзных или более старых "
            "проблем. Увеличьте limit или сузьте фильтр (severities, host, hostgroup).",
        ]
    if not items:
        return "\n".join(lines)

    active = sum(1 for item in items if item["resolved_at"] is None)
    by_severity = _count_by(items, lambda item: item["severity"])
    by_host = _count_by(items, lambda item: item["host"])
    if historical:
        lines += [
            "",
            "📈 **Общая статистика:**",
            f"   • Всего проблем: {total}" + (f" (в отчёте: {shown})" if incomplete else ""),
            f"   • Активных: {active}",
            f"   • Решённых: {shown - active}",
        ]
    note = " (по показанным)" if incomplete else ""
    lines += ["", f"📊 **Сводка по серьёзности{note}:**"]
    for code in sorted(by_severity, reverse=True):
        lines.append(f"   {SEVERITY_EMOJI[code]} {SEVERITY_NAMES[code]}: {by_severity[code]}")
    if len(by_host) > 1 and group_by != "severity":
        top_hosts = sorted(by_host.items(), key=lambda pair: pair[1], reverse=True)
        lines += ["", f"🖥️ **Сводка по хостам{note}:**"]
        lines += [f"   • {host}: {count}" for host, count in top_hosts[:_HOST_SUMMARY_LIMIT]]
        if len(top_hosts) > _HOST_SUMMARY_LIMIT:
            lines.append(f"   • …и ещё {len(top_hosts) - _HOST_SUMMARY_LIMIT} хостов")

    show_host = group_by != "host"
    if group_by == "none":
        lines.append("")
        for index, item in enumerate(items, 1):
            lines += _problem_lines(index, item, show_host=True, historical=historical)
    else:
        for title, group in _grouped(items, group_by):
            lines += ["", f"### {title} ({plural(len(group), 'проблема', 'проблемы', 'проблем')})"]
            for index, item in enumerate(group, 1):
                lines += _problem_lines(index, item, show_host=show_host, historical=historical)
    return "\n".join(lines)


def build_payload(
    items: list[dict],
    *,
    host: str | None,
    hostgroup: str | None,
    period: str,
    period_from: str | None,
    period_till: str | None,
    timezone: str,
    total: int,
    filtered_disabled: int = 0,
) -> dict:
    """Те же данные в структурированном виде — для переменных узла «Инструмент» в workflow."""
    active = sum(1 for item in items if item["resolved_at"] is None)
    by_severity = _count_by(items, lambda item: item["severity"])
    by_host = _count_by(items, lambda item: item["host"])
    return {
        "success": True,
        "scope": {"host": host, "hostgroup": hostgroup},
        "period": {"type": period, "from": period_from, "till": period_till},
        "timezone": timezone,
        "total": total,
        "shown": len(items),
        "filtered_disabled": filtered_disabled,
        "active": active,
        "resolved": len(items) - active,
        "by_severity": {SEVERITY_KEYS[code]: by_severity[code] for code in sorted(by_severity, reverse=True)},
        "by_host": dict(sorted(by_host.items(), key=lambda pair: pair[1], reverse=True)),
        "problems": [
            {
                "eventid": item["eventid"],
                "name": item["name"],
                "severity": SEVERITY_KEYS[item["severity"]],
                "severity_code": item["severity"],
                "host": item["host"],
                "started_at": item["started_at"],
                "resolved_at": item["resolved_at"],
                "duration": item["duration"],
                "duration_seconds": item["duration_seconds"],
                "acknowledged": item["acknowledged"],
                "ack_message": item["ack_message"],
                "opdata": item["opdata"],
                "suppressed": item["suppressed"],
                "groups": item["groups_list"],
            }
            for item in items
        ],
    }
