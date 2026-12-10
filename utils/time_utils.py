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


# Точные написания единиц (все падежи и сокращения) → секунды. Префиксное совпадение
# не используем: «через» началось бы с «ч» и превратилось в часы.
_DURATION_UNITS = {
    **{t: 1 for t in ("s", "sec", "secs", "second", "seconds", "с", "сек", "секунда", "секунды", "секунд", "секунду")},
    **{t: 60 for t in ("m", "min", "mins", "minute", "minutes", "м", "мин", "минута", "минуты", "минут", "минуту", "мините")},
    **{t: 3600 for t in ("h", "hr", "hrs", "hour", "hours", "ч", "час", "часа", "часов", "часу")},
    **{t: 86400 for t in ("d", "day", "days", "сутки", "суток", "сут", "суткам", "день", "дня", "дней", "дню")},
    **{t: 7 * 86400 for t in ("w", "wk", "week", "weeks", "нед", "неделя", "недели", "недель", "неделю", "неделе", "н")},
    **{t: 30 * 86400 for t in ("mo", "month", "months", "мес", "месяц", "месяца", "месяцев", "месяце")},
}
# Слова вместо чисел: «два часа», «полтора часа».
_DURATION_WORDS = {
    "пол": 0.5, "половина": 0.5, "половины": 0.5, "полторы": 1.5, "полтора": 1.5,
    "один": 1, "одна": 1, "одну": 1, "два": 2, "две": 2, "три": 3, "четыре": 4,
    "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10,
    "двенадцать": 12, "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50, "шестьдесят": 60,
}
# Число, возможно слитно с единицей: «2h», «45с», «1,5».
_DURATION_TOKEN = re.compile(r"(\d+(?:[.,]\d+)?)([a-zа-яё]*)", re.IGNORECASE | re.UNICODE)
_WORD_TOKEN = re.compile(r"[a-zа-яё]+", re.IGNORECASE | re.UNICODE)
# Следующее слово с пропускаемыми пробелами — единица сразу после числа/слова («2 ч»).
_NEXT_WORD = re.compile(r"\s*([a-zа-яё]+)", re.IGNORECASE | re.UNICODE)
_UNLIMITED = {"навсегда", "бессрочно", "indefinitely", "unlimited", "forever", "∞", "0"}


def _consume_unit(raw: str, index: int) -> "tuple[int | None, int]":
    """Если следующее слово (через пробел) — единица длительности, возвращает её множитель и новый индекс."""
    nxt = _NEXT_WORD.match(raw, index)
    if nxt:
        factor = _DURATION_UNITS.get(nxt.group(1).rstrip("."))
        if factor is not None:
            return factor, nxt.end()
    return None, index


def parse_duration(value: Any) -> int:
    """Длительность строкой → секунды: «2h», «90m», «2 ч 30 мин», «два часа», «1.5h».

    Голое число — секунды. «навсегда», «бессрочно», «0» → 0 (в Zabbix suppress_until=0
    означает бессрочное подавление). Пустое значение — ValueError: молча принимать
    длительность за 0 нельзя, это разные смыслы («скрыть навсегда» и «не скрывать»).
    """
    raw = "" if value is None else str(value).strip().lower().replace("\xa0", " ")
    if not raw:
        raise ValueError("Не указана длительность.")
    if raw in _UNLIMITED:
        return 0
    if re.fullmatch(r"\d+(?:[.,]\d+)?", raw):  # голое число — секунды
        return int(round(float(raw.replace(",", "."))))

    total = 0.0
    index = 0
    found = False
    while index < len(raw):
        token = _DURATION_TOKEN.match(raw, index)
        if token and token.group(1):
            number = float(token.group(1).replace(",", "."))
            unit_part = token.group(2)
            index = token.end()
            if unit_part:
                factor = _DURATION_UNITS.get(unit_part.rstrip("."))
                if factor is None:
                    raise ValueError(f"Неизвестная единица длительности «{unit_part}».")
                total += number * factor
            else:
                factor, index = _consume_unit(raw, index)
                total += number * factor if factor is not None else number  # без единицы — секунды
            found = True
            continue
        word = _WORD_TOKEN.match(raw, index)
        if word:
            token_text = word.group(0).rstrip(".")
            if token_text in _DURATION_WORDS:
                number = _DURATION_WORDS[token_text]
                index = word.end()
                factor, index = _consume_unit(raw, index)
                total += number * factor if factor is not None else number  # «пять» без единицы — секунды
                found = True
                continue
            if token_text in _DURATION_UNITS:  # единица без числа = одна («минуту»)
                total += _DURATION_UNITS[token_text]
                index = word.end()
                found = True
                continue
            index = word.end()  # служебное слово («через», «на») — пропускаем
            continue
        index += 1  # пробелы, знаки препинания

    if not found:
        raise ValueError(
            f"Не удалось разобрать длительность «{value}». "
            "Формат: «2h», «30m», «1d», «2 ч 30 мин» или «навсегда»."
        )
    if total <= 0:
        raise ValueError(f"Длительность «{value}» должна быть больше нуля.")
    return int(round(total))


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
