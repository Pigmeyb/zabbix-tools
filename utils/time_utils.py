"""Часовой пояс, разбор дат и форматирование времени для отчётов."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

DEFAULT_TIMEZONE = "Europe/Moscow"
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# Форматы, которые понимают time_from / time_till, кроме ISO 8601.
_DATE_FORMATS = (
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%d.%m.%Y",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)
_FIXED_OFFSET = re.compile(r"^(?:utc|gmt)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)
_UNIX_TIME = re.compile(r"^\d+(?:\.0+)?$")


def resolve_timezone(name: str | None) -> tzinfo:
    """Имя зоны IANA («Europe/Moscow») или фиксированное смещение («+03:00») → tzinfo.

    Часовой пояс обязателен: плагин выполняется в контейнере Dify, и без явной зоны
    время в отчётах оказалось бы в UTC процесса, а не в времени Zabbix.
    """
    value = (name or "").strip() or DEFAULT_TIMEZONE
    offset = _FIXED_OFFSET.fullmatch(value)
    if offset:
        sign, hours, minutes = offset.groups()
        delta = timedelta(hours=int(hours), minutes=int(minutes or 0))
        if delta > timedelta(hours=24):
            raise ValueError(f"Недопустимое смещение часового пояса «{value}».")
        return timezone(-delta if sign == "-" else delta, value)
    unknown = (
        f"Неизвестный часовой пояс «{value}». Укажите имя из базы IANA "
        "(например, Europe/Moscow) или фиксированное смещение (например, +03:00)."
    )
    try:
        return ZoneInfo(value)
    except ZoneInfoNotFoundError:
        if available_timezones():
            raise ValueError(unknown) from None
        raise ValueError(
            f"Часовой пояс «{value}» недоступен: в системе нет базы часовых поясов. "
            "Укажите фиксированное смещение, например +03:00."
        ) from None
    except (ValueError, KeyError):
        raise ValueError(unknown) from None


def parse_moment(value: Any, tz: tzinfo) -> datetime:
    """Unix-время или дата/время строкой → datetime с зоной.

    Строка принимается в ISO 8601 («2026-11-25 10:00:00», «2026-11-25T10:00+03:00»),
    а также в виде «ДД.ММ.ГГГГ» или «ГГГГ-ММ-ДД». Время без явной зоны трактуется в tz.
    """
    if value is None or isinstance(value, bool):
        raise ValueError("Не задана дата.")
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError("Дата должна быть конечным числом Unix-времени.")
        return datetime.fromtimestamp(value, tz=timezone.utc)
    text = str(value).strip()
    if not text:
        raise ValueError("Не задана дата.")
    if _UNIX_TIME.fullmatch(text) and float(text) >= 10**8:
        return datetime.fromtimestamp(int(float(text)), tz=timezone.utc)
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        for date_format in _DATE_FORMATS:
            try:
                parsed = datetime.strptime(text, date_format)
                break
            except ValueError:
                continue
    if parsed is None:
        raise ValueError(
            f"Не удалось разобрать дату «{text}». Используйте «YYYY-MM-DD HH:MM:SS» или Unix-время."
        )
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)


def format_ts(clock: Any, tz: tzinfo) -> str:
    """Unix-время (число или строка из ответа Zabbix) → «YYYY-MM-DD HH:MM:SS» в tz."""
    return datetime.fromtimestamp(int(float(clock)), tz).strftime(TIME_FORMAT)


def format_duration(seconds: int) -> str:
    """Число секунд → компактная длительность: «2 ч 15 мин», «3 дн 4 ч»."""
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days} дн {hours} ч"
    if hours:
        return f"{hours} ч {minutes} мин"
    if minutes:
        return f"{minutes} мин {secs} с"
    return f"{secs} с"
