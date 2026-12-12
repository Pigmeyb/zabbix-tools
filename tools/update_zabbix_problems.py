"""Инструмент update_zabbix_problems: подтверждение, закрытие, смена серьёзности и suppress проблем."""

# Без `from __future__ import annotations`: загрузчик SDK выполняет этот файл, не регистрируя
# модуль в sys.modules, а dataclasses разрешает строковые аннотации именно через sys.modules.
import logging
import re
import time
from collections.abc import Generator
from dataclasses import dataclass, field
from typing import Any

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage

from utils.report import SEVERITY_EMOJI, SEVERITY_NAMES, parse_severities, plural
from utils.time_utils import format_duration, format_ts, parse_duration
from utils.tool_base import UNEXPECTED_ERROR, ZabbixToolMixin, text
from utils.zabbix_api import ZabbixApiError, ZabbixClient

logger = logging.getLogger(__name__)

# Биты маски action метода event.acknowledge (Zabbix API).
ACTION_CLOSE = 1
ACTION_ACKNOWLEDGE = 2
ACTION_MESSAGE = 4
ACTION_SEVERITY = 8
ACTION_SUPPRESS = 32

MAX_LIMIT = 500
DEFAULT_LIMIT = 100
CHUNK_SIZE = 50  # событий в одном вызове event.acknowledge
REPORT_SHOWN = 30  # сколько проблем перечисляем в текстовом отчёте
DEFAULT_MESSAGE = "Обновлено через Dify zabbix_tools"

# Общие поля события, как в get_zabbix_problems.
_EVENT_FIELDS = ["eventid", "objectid", "name", "severity", "clock", "acknowledged", "suppressed"]

_LIST_SPLIT = re.compile(r"[,;\n\r]+")


def _to_int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _parse_int(value: Any, name: str, *, default: int, high: int) -> int:
    """Целочисленный параметр (модель присылает число или строку); результат ограничен 1…high."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"Параметр {name} должен быть целым числом, получено «{value}».") from None
    return max(1, min(high, number))


def _parse_bool(value: Any, default: bool = False) -> bool:
    """Логический параметр: из узла «Tool» приходит bool, из агента — строка."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y", "да")


@dataclass
class _Options:
    """Разобранные параметры вызова."""

    hosts: list[str] = field(default_factory=list)
    hostgroup: str = ""
    problem_contains: str = ""
    severities: list[int] = field(default_factory=list)
    message: str = ""
    close: bool = False
    acknowledge: bool = False
    new_severity: int | None = None
    suppress_seconds: int | None = None  # None — не скрывать; 0 — бессрочно
    limit: int = DEFAULT_LIMIT
    action: int = 0
    skipped_disabled: int = 0  # проблемы отключённых триггеров/немониторимых хостов


def _parse_severity_one(value: Any) -> int | None:
    """new_severity: одно имя/число уровня → код 0–5 (не список: менять на «несколько» бессмысленно)."""
    raw = text(value)
    if not raw:
        return None
    parts = [p for p in _LIST_SPLIT.split(raw) if p.strip().strip("'\"[]")]
    if len(parts) != 1:
        raise ValueError(
            f"new_severity должен содержать один уровень серьёзности, получено «{value}». "
            "Допустимы: not_classified, information, warning, average, high, disaster."
        )
    codes = parse_severities(parts[0])
    if len(codes) != 1:
        raise ValueError(f"Не удалось разобрать new_severity=«{value}».")
    return codes[0]


def _parse_options(tool_parameters: dict[str, Any]) -> _Options:
    hosts = [part.strip() for part in _LIST_SPLIT.split(text(tool_parameters.get("host"))) if part.strip()]
    suppress_raw = text(tool_parameters.get("suppress_for"))
    options = _Options(
        hosts=hosts,
        hostgroup=text(tool_parameters.get("hostgroup")),
        problem_contains=text(tool_parameters.get("problem_contains")).lower(),
        severities=parse_severities(tool_parameters.get("severities")),
        message=text(tool_parameters.get("message")),
        close=_parse_bool(tool_parameters.get("close")),
        acknowledge=_parse_bool(tool_parameters.get("acknowledge")),
        new_severity=_parse_severity_one(tool_parameters.get("new_severity")),
        suppress_seconds=parse_duration(suppress_raw) if suppress_raw else None,
        limit=_parse_int(tool_parameters.get("limit"), "limit", default=DEFAULT_LIMIT, high=MAX_LIMIT),
    )
    action = 0
    if options.close:
        action |= ACTION_CLOSE
    if options.acknowledge:
        action |= ACTION_ACKNOWLEDGE
    if options.new_severity is not None:
        action |= ACTION_SEVERITY
    if options.suppress_seconds is not None:
        action |= ACTION_SUPPRESS
    if not action and not options.message:
        raise ValueError(
            "Не указано ни одного действия. Задайте хотя бы одно: acknowledge, close, new_severity, "
            "suppress_for или message (комментарий без прочих действий)."
        )
    if options.close and options.suppress_seconds is not None:
        raise ValueError(
            "Параметры close и suppress_for исключают друг друга: закрытую проблему нельзя скрыть. "
            "Выполните операции двумя отдельными вызовами или выберите одно."
        )
    if options.message:
        action |= ACTION_MESSAGE
    elif action:
        options.message = DEFAULT_MESSAGE
        action |= ACTION_MESSAGE
    options.action = action
    return options


def _actions_description(options: _Options) -> str:
    parts = []
    if options.acknowledge:
        parts.append("подтверждены")
    if options.close:
        parts.append("закрыты")
    if options.new_severity is not None:
        parts.append(f"серьёзность → {SEVERITY_NAMES[options.new_severity]}")
    if options.suppress_seconds is not None:
        parts.append(
            "скрыты (suppress) бессрочно"
            if options.suppress_seconds == 0
            else f"скрыты (suppress) на {format_duration(options.suppress_seconds)}"
        )
    if options.message and options.message != DEFAULT_MESSAGE:
        parts.append(f"комментарий «{options.message}»")
    return ", ".join(parts) if parts else "добавлен комментарий"


class UpdateZabbixProblemsTool(ZabbixToolMixin, Tool):
    def _invoke(self, tool_parameters: dict[str, Any]) -> Generator[ToolInvokeMessage, None, None]:
        try:
            options = _parse_options(tool_parameters)
            client, tz = self._connect()
            scope_label = self._describe_scope(options.hosts, options.hostgroup)
            problems = self._load_problems(client, options)
            if not problems:
                skipped_note = (
                    f" 🚫 Пропущено по отключённым триггерам/хостам: {options.skipped_disabled}."
                    if options.skipped_disabled
                    else ""
                )
                yield self.create_text_message(
                    f"✅ Активных проблем {scope_label} под условие обновления не найдено — ничего не изменено.{skipped_note} "
                    f"Часовой пояс: {tz}."
                )
                yield self.create_json_message(
                    {"success": True, "scope": scope_label, "actions": _actions_description(options),
                     "matched": 0, "skipped_disabled": options.skipped_disabled, "updated": [], "errors": []}
                )
                return
            if len(problems) > options.limit:
                raise ValueError(
                    f"Под условие подошло {plural(len(problems), 'проблема', 'проблемы', 'проблем')} — "
                    f"это больше limit={options.limit}. Ничего не изменено. Уточните фильтр "
                    f"(host, hostgroup, problem_contains, severities) или увеличьте limit (максимум {MAX_LIMIT})."
                )
            updated, errors = self._apply(client, options, problems)
        except (ZabbixApiError, ValueError) as error:
            yield from self._failure(str(error))
            return
        except Exception:
            logger.exception("update_zabbix_problems: непредвиденная ошибка")
            yield from self._failure(UNEXPECTED_ERROR)
            return
        yield self.create_text_message(self._report(options, problems, updated, errors, tz))
        yield self.create_json_message(self._payload(options, problems, updated, errors, tz))

    @staticmethod
    def _describe_scope(hosts: list[str], hostgroup: str) -> str:
        if hosts:
            return "на хосте(ах) «" + ", ".join(hosts) + "»"
        if hostgroup:
            return f"в группах с именем, содержащим «{hostgroup}» (включая вложенные)"
        return "во всей инфраструктуре"

    def _load_problems(self, client: ZabbixClient, options: _Options) -> list[dict]:
        """Активные проблемы в выбранной области + фильтры по имени и серьёзности."""
        # ВАЖНО: problem.get НЕ принимает selectHosts (в отличие от event.get) — это ошибка
        # на реальном сервере. Хост берём из trigger.get по objectid, как в get_zabbix_problems.
        params: dict[str, Any] = {
            "output": _EVENT_FIELDS,
            "source": 0,  # проблемы триггеров — как в «Monitoring → Problems»
            "object": 0,
            "sortfield": ["eventid"],
            "sortorder": ["DESC"],
        }
        if options.hosts:
            params["hostids"] = self._resolve_hosts(client, options.hosts)
        elif options.hostgroup:
            params["groupids"] = self._resolve_groups(client, options.hostgroup)
        problems = client.call("problem.get", params)
        if not isinstance(problems, list):
            raise ZabbixApiError("Zabbix API вернул неожиданный ответ на problem.get.")
        problems = [event for event in problems if isinstance(event, dict)]

        # Хосты и отсев проблем отключённых триггеров/немониторимых хостов (monitored=True).
        trigger_ids = sorted({str(event["objectid"]) for event in problems if event.get("objectid")})
        host_by_trigger: dict[str, dict] = {}
        if trigger_ids:
            triggers = client.call(
                "trigger.get",
                {
                    "triggerids": trigger_ids,
                    "output": ["triggerid"],
                    "selectHosts": ["hostid", "host", "name"],
                    "monitored": True,
                },
            )
            host_by_trigger = {
                str(trigger["triggerid"]): trigger["hosts"][0]
                for trigger in triggers or []
                if isinstance(trigger, dict) and trigger.get("hosts")
            }
        options.skipped_disabled = sum(1 for event in problems if str(event.get("objectid")) not in host_by_trigger)

        items: list[dict] = []
        for event in problems:
            name = str(event.get("name") or "").strip()
            if options.problem_contains and options.problem_contains not in name.lower():
                continue
            code = max(0, min(len(SEVERITY_NAMES) - 1, _to_int(event.get("severity"))))
            if options.severities and code not in options.severities:
                continue
            if str(event.get("objectid")) not in host_by_trigger:
                continue  # отключённый триггер / не мониторится — не обновляем
            host = host_by_trigger.get(str(event.get("objectid")), {})
            items.append(
                {
                    "eventid": str(event.get("eventid", "")),
                    "name": name or f"Проблема по триггеру #{event.get('objectid')}",
                    "severity": code,
                    "host": str(host.get("name") or host.get("host") or "—"),
                    "clock": _to_int(event.get("clock")),
                    "acknowledged": _to_int(event.get("acknowledged")) > 0,
                    "suppressed": _to_int(event.get("suppressed")) > 0,
                }
            )
        return items

    @staticmethod
    def _resolve_hosts(client: ZabbixClient, names: list[str]) -> list[str]:
        """Имена хостов (техническое или видимое) → hostids; ненайденные — ошибка со списком."""
        hostids: list[str] = []
        missing: list[str] = []
        for name in names:
            found: list[dict] = []
            for field in ("host", "name"):
                found = client.call(
                    "host.get",
                    {"output": ["hostid", "host", "name"], "filter": {field: [name]}},
                )
                if isinstance(found, list) and found:
                    break
            if isinstance(found, list) and found:
                hostids.extend(str(host["hostid"]) for host in found if host.get("hostid"))
            else:
                missing.append(name)
        if missing:
            raise ZabbixApiError(
                f"Хост(ы) не найдены в Zabbix или недоступны пользователю токена: {', '.join(missing)}. "
                "Ничего не изменено. Укажите технические (Host name) или видимые имена хостов."
            )
        return sorted(set(hostids))

    @staticmethod
    def _resolve_groups(client: ZabbixClient, pattern: str) -> list[str]:
        """Частичное имя группы → groupids вместе с вложенными.

        В Zabbix 7 имена вложенных групп — пути («СПС/Фиолент»), поэтому подстрока
        покрывает и группу, и всё её дерево.
        """
        groups = client.call("hostgroup.get", {"output": ["groupid", "name"]})
        if not isinstance(groups, list):
            raise ZabbixApiError("Zabbix API вернул неожиданный ответ на hostgroup.get.")
        needle = pattern.lower()
        matched = [str(group["groupid"]) for group in groups if needle in str(group.get("name", "")).lower()]
        if not matched:
            raise ZabbixApiError(
                f"Групп хостов с «{pattern}» в имени не найдено (или у пользователя токена нет к ним доступа). "
                "Ничего не изменено."
            )
        return matched

    @staticmethod
    def _apply(client: ZabbixClient, options: _Options, problems: list[dict]) -> "tuple[list[str], list[str]]":
        """event.acknowledge чанками; возврат (список обновлённых eventid, список ошибок чанков)."""
        suppress_until: int | None = None
        if options.suppress_seconds is not None:
            suppress_until = 0 if options.suppress_seconds == 0 else int(time.time()) + options.suppress_seconds
        eventids = [item["eventid"] for item in problems]
        updated: list[str] = []
        errors: list[str] = []
        for start in range(0, len(eventids), CHUNK_SIZE):
            chunk = eventids[start : start + CHUNK_SIZE]
            try:
                accepted = client.acknowledge_events(
                    chunk,
                    options.action,
                    message=options.message,
                    severity=options.new_severity,
                    suppress_until=suppress_until,
                )
                updated.extend(accepted if accepted else chunk)
            except ZabbixApiError as error:
                errors.append(f"чанк из {len(chunk)} проблем: {error}")
        return updated, errors

    def _report(
        self,
        options: _Options,
        problems: list[dict],
        updated: list[str],
        errors: list[str],
        tz: Any,
    ) -> str:
        scope_label = self._describe_scope(options.hosts, options.hostgroup)
        lines = [
            f"🔧 Обновлено проблем {scope_label}: {plural(len(updated), 'проблема', 'проблемы', 'проблем')} "
            f"(действия: {_actions_description(options)})."
        ]
        if options.skipped_disabled:
            lines.append(
                f"🚫 Пропущено по отключённым триггерам/хостам: {options.skipped_disabled} — не обновлены."
            )
        for item in problems[:REPORT_SHOWN]:
            marks = []
            if options.close:
                marks.append("закрыта")
            if options.acknowledge:
                marks.append("подтверждена")
            if options.new_severity is not None:
                marks.append(f"→ {SEVERITY_NAMES[options.new_severity]}")
            if options.suppress_seconds is not None:
                marks.append(
                    "скрыта бессрочно"
                    if options.suppress_seconds == 0
                    else f"скрыта на {format_duration(options.suppress_seconds)}"
                )
            started = f", с {format_ts(item['clock'], tz)}" if item["clock"] else ""
            lines.append(
                f"   • {SEVERITY_EMOJI[item['severity']]} [{item['host']}] {item['name']} — {' + '.join(marks) or 'комментарий'}{started}"
            )
        if len(problems) > REPORT_SHOWN:
            lines.append(f"   • …и ещё {len(problems) - REPORT_SHOWN}")
        if errors:
            lines.append(f"⚠️ Ошибки применения ({len(errors)}): " + "; ".join(errors))
        if not errors:
            lines.append(f"✅ Все изменения записаны в Zabbix ({format_ts(int(time.time()), tz)}).")
        return "\n".join(lines)

    def _payload(
        self,
        options: _Options,
        problems: list[dict],
        updated: list[str],
        errors: list[str],
        tz: Any,
    ) -> dict:
        updated_set = set(updated)
        return {
            "success": not errors,
            "scope": self._describe_scope(options.hosts, options.hostgroup),
            "actions": {
                "acknowledge": options.acknowledge,
                "close": options.close,
                "new_severity": SEVERITY_NAMES[options.new_severity] if options.new_severity is not None else None,
                "suppress_seconds": options.suppress_seconds,
                "message": options.message,
            },
            "timezone": str(tz),
            "matched": len(problems),
            "skipped_disabled": options.skipped_disabled,
            "updated": sorted(updated),
            "failed": [item["eventid"] for item in problems if item["eventid"] not in updated_set],
            "errors": errors,
            "problems": [
                {
                    "eventid": item["eventid"],
                    "host": item["host"],
                    "name": item["name"],
                    "severity": SEVERITY_NAMES[item["severity"]],
                    "started_at": format_ts(item["clock"], tz) if item["clock"] else None,
                }
                for item in problems
            ],
        }
