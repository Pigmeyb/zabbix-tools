"""Инструмент get_zabbix_problems: активные проблемы Zabbix либо все проблемы за период."""

# Без `from __future__ import annotations`: загрузчик SDK выполняет этот файл, не регистрируя
# модуль в sys.modules, а dataclasses разрешает строковые аннотации именно через sys.modules.
import logging
import time
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import tzinfo
from typing import Any

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage

from utils.report import SEVERITY_KEYS, build_payload, parse_severities, render_report
from utils.time_utils import format_duration, format_ts, parse_moment
from utils.tool_base import UNEXPECTED_ERROR, ZabbixToolMixin, text
from utils.zabbix_api import ZabbixApiError, ZabbixClient

logger = logging.getLogger(__name__)

PERIOD_SECONDS = {"last_24h": 86400, "last_7d": 7 * 86400, "last_30d": 30 * 86400}
PERIOD_ALIASES = {"last_week": "last_7d", "last_month": "last_30d"}
PERIOD_TITLES = {
    "current": "(активные)",
    "last_24h": "(за 24 часа, включая решённые)",
    "last_7d": "(за 7 дней, включая решённые)",
    "last_30d": "(за 30 дней, включая решённые)",
}
GROUP_MODES = ("host", "severity", "none")
MAX_LIMIT = 1000

# Общие поля события; у problem.get время решения в r_clock, у event.get — только id события восстановления.
_EVENT_FIELDS = ["eventid", "objectid", "name", "severity", "clock", "ns", "acknowledged", "suppressed", "opdata"]


@dataclass
class _Options:
    """Разобранные параметры вызова; поля *_from и *_till заполняются при выполнении."""

    host: str = ""
    hostgroup: str = ""
    limit: int = 50
    severities: list[int] = field(default_factory=list)
    group_by: str = "host"
    period: str = "current"
    time_from: Any = None
    time_till: Any = None
    host_label: str = ""
    period_from: int | None = None
    period_till: int | None = None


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


def _parse_options(tool_parameters: dict[str, Any]) -> _Options:
    period = text(tool_parameters.get("time_period")).lower() or "current"
    period = PERIOD_ALIASES.get(period, period)
    if period != "current" and period != "custom" and period not in PERIOD_SECONDS:
        raise ValueError(
            f"Неизвестный период time_period=«{tool_parameters.get('time_period')}». "
            "Допустимы: current, last_24h, last_7d, last_30d, custom."
        )
    group_by = text(tool_parameters.get("group_by")).lower() or "host"
    if group_by not in GROUP_MODES:
        raise ValueError(
            f"Неизвестная группировка group_by=«{tool_parameters.get('group_by')}». "
            "Допустимы: host, severity, none."
        )
    return _Options(
        host=text(tool_parameters.get("host")),
        hostgroup=text(tool_parameters.get("hostgroup")),
        limit=_parse_int(tool_parameters.get("limit"), "limit", default=50, high=MAX_LIMIT),
        severities=parse_severities(tool_parameters.get("severities")),
        group_by=group_by,
        period=period,
        time_from=tool_parameters.get("time_from"),
        time_till=tool_parameters.get("time_till"),
    )


def _last_message(acknowledges: Any) -> str:
    """Текст последнего содержательного комментария к проблеме."""
    notes = sorted(
        (ack for ack in acknowledges or [] if isinstance(ack, dict)),
        key=lambda ack: _to_int(ack.get("clock")),
    )
    return next((str(ack["message"]).strip() for ack in reversed(notes) if str(ack.get("message") or "").strip()), "")


class GetZabbixProblemsTool(ZabbixToolMixin, Tool):
    def _invoke(self, tool_parameters: dict[str, Any]) -> Generator[ToolInvokeMessage, None, None]:
        try:
            options = _parse_options(tool_parameters)
            include_json = _parse_bool(tool_parameters.get("include_json"))
            client, tz = self._connect()
            problems, total, filtered_disabled = self._load(client, tz, options)
        except (ZabbixApiError, ValueError) as error:
            yield from self._failure(str(error))
            return
        except Exception:
            logger.exception("get_zabbix_problems: непредвиденная ошибка")
            yield from self._failure(UNEXPECTED_ERROR)
            return
        yield self.create_text_message(self._text_report(problems, tz, options, total, filtered_disabled))
        # JSON по умолчанию не отдаём: агенту достаточно текста, а дубль отчёта
        # занимает контекст модели. JSON нужен узлу «Tool» в workflow.
        if include_json:
            yield self.create_json_message(self._payload(problems, tz, options, total, filtered_disabled))

    def _load(self, client: ZabbixClient, tz: tzinfo, options: _Options) -> "tuple[list[dict], int, int]":
        """Возвращает проблемы (не больше limit), сколько их всего и сколько скрыто по отключённым триггерам/хостам."""
        # problem.get отдаёт только открытые и недавно решённые проблемы; история за период
        # (включая давние решённые) доступна через event.get.
        historical = options.period != "current"
        method = "event.get" if historical else "problem.get"
        params: dict[str, Any] = {
            "output": [*_EVENT_FIELDS, "r_eventid" if historical else "r_clock"],
            "selectAcknowledges": ["userid", "clock", "message", "action"],
            "source": 0,  # только проблемы триггеров — как в «Monitoring → Problems»
            "object": 0,
            "sortfield": ["eventid"],
            "sortorder": ["DESC"],
        }
        if historical:
            params["value"] = 1  # события-проблемы без событий восстановления
        self._apply_scope(client, options, params)

        if options.period == "custom":
            options.period_from, options.period_till = self._custom_range(options, tz)
        elif historical:
            now = int(time.time())
            options.period_from, options.period_till = now - PERIOD_SECONDS[options.period], now
        if historical:
            params["time_from"], params["time_till"] = options.period_from, options.period_till

        events, maybe_more = self._fetch_by_severity(client, method, params, options)
        items, filtered_disabled = self._enrich(client, tz, events, method)
        total = len(items)
        if maybe_more:
            # Серверный подсчёт включает и скрытые по отключённым триггерам — итог может
            # быть чуть больше показанного, это осознанно (лучше честное «больше»).
            total = self._count_total(client, method, params, options)
        if not items and not options.host and not options.hostgroup:
            # «Проблем нет» и «нет доступа к хостам» выглядят одинаково: Zabbix в обоих
            # случаях возвращает пустой список. Проверяем, что хосты вообще видны.
            if _to_int(client.call("host.get", {"output": ["hostid"], "countOutput": True})) == 0:
                raise ZabbixApiError(
                    "Список проблем пуст, потому что у пользователя API-токена нет доступа ни к одному хосту. "
                    "Выдайте его группе пользователей права Read на группы хостов в Zabbix."
                )
        return items, total, filtered_disabled

    @staticmethod
    def _apply_scope(client: ZabbixClient, options: _Options, params: dict[str, Any]) -> None:
        """Ограничивает выборку хостом или группой хостов (хост приоритетнее, как в исходнике)."""
        if options.host:
            found: list[dict] = []
            for field in ("host", "name"):  # техническое имя, затем видимое
                found = client.call(
                    "host.get",
                    {"output": ["hostid", "host", "name"], "filter": {field: [options.host]}},
                )
                if isinstance(found, list) and found:
                    break
            if not isinstance(found, list) or not found:
                raise ZabbixApiError(
                    f"Хост «{options.host}» не найден в Zabbix (или у пользователя токена нет к нему доступа). "
                    "Укажите техническое имя хоста (Host name) или видимое имя (Visible name)."
                )
            params["hostids"] = [host["hostid"] for host in found]
            options.host_label = str(found[0].get("name") or found[0].get("host") or options.host)
        elif options.hostgroup:
            groups = client.call(
                "hostgroup.get",
                {"output": ["groupid", "name"], "filter": {"name": [options.hostgroup]}},
            )
            if not isinstance(groups, list) or not groups:
                raise ZabbixApiError(
                    f"Группа хостов «{options.hostgroup}» не найдена в Zabbix "
                    "(или у пользователя токена нет к ней доступа)."
                )
            params["groupids"] = [groups[0]["groupid"]]

    @staticmethod
    def _custom_range(options: _Options, tz: tzinfo) -> "tuple[int, int]":
        if options.time_from is None or options.time_till is None:
            raise ValueError(
                "Для time_period=custom укажите оба параметра: time_from и time_till "
                "(например, «2026-11-20 09:00:00»)."
            )
        start = parse_moment(options.time_from, tz)
        end = parse_moment(options.time_till, tz)
        if start > end:
            raise ValueError(
                f"time_from ({format_ts(start.timestamp(), tz)}) позже "
                f"time_till ({format_ts(end.timestamp(), tz)})."
            )
        return int(start.timestamp()), int(end.timestamp())

    @staticmethod
    def _fetch_by_severity(
        client: ZabbixClient, method: str, params: dict[str, Any], options: _Options
    ) -> "tuple[list[dict], bool]":
        """Забирает самые серьёзные проблемы уровнями сверху вниз, всего не больше limit.

        Zabbix не умеет сортировать по серьёзности (только по eventid), поэтому иначе
        в limit попадали бы просто последние проблемы, а старые аварии оставались за кадром.
        Возвращает (события, могло ли остаться больше limit).
        """
        levels = options.severities or list(range(len(SEVERITY_KEYS) - 1, -1, -1))
        events: list[dict] = []
        remaining = options.limit
        maybe_more = False
        for level in levels:
            if remaining <= 0:
                break
            batch = client.call(method, {**params, "severities": [level], "limit": remaining})
            if not isinstance(batch, list):
                raise ZabbixApiError(f"Zabbix API вернул неожиданный ответ на {method}.")
            events.extend(event for event in batch if isinstance(event, dict))
            maybe_more = maybe_more or len(batch) == remaining
            remaining -= len(batch)
        return events, maybe_more

    @staticmethod
    def _count_total(client: ZabbixClient, method: str, params: dict[str, Any], options: _Options) -> int:
        """Сколько всего проблем в выборке — чтобы честно сказать, что отчёт неполный."""
        keys = ("source", "object", "value", "hostids", "groupids", "time_from", "time_till")
        count_params: dict[str, Any] = {key: params[key] for key in keys if key in params}
        if options.severities:
            count_params["severities"] = options.severities
        count_params.update({"output": ["eventid"], "countOutput": True})
        return _to_int(client.call(method, count_params))

    @staticmethod
    def _enrich(client: ZabbixClient, tz: tzinfo, events: list[dict], method: str) -> "tuple[list[dict], int]":
        """Добавляет к событиям хост, время решения, длительность и комментарий; сортирует.

        Запрашивает только триггеры, которые мониторятся прямо сейчас (monitored=True):
        проблемы по отключённым триггерам/хостам Zabbix держит в problem/event API,
        поэтому их отсеиваем здесь и возвращаем количество скрытых.
        """
        events = [event for event in events if isinstance(event, dict)]
        if not events:
            return [], 0

        triggers = client.call(
            "trigger.get",
            {
                "triggerids": sorted({str(event["objectid"]) for event in events if event.get("objectid")}),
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
        # Триггер не вернулся → он отключён, хост не мониторится или сам триггер удалён.
        filtered_disabled = sum(1 for event in events if str(event.get("objectid")) not in host_by_trigger)
        events = [event for event in events if str(event.get("objectid")) in host_by_trigger]
        if not events:
            return [], filtered_disabled

        # Группы хостов для колонки «Группа хостов» и JSON.
        # ВАЖНО: на Zabbix 6.0+ параметр называется selectHostGroups (selectGroups
        # молча игнорируется), а поле в ответе — hostgroups.
        host_ids = sorted({h["hostid"] for h in host_by_trigger.values() if h.get("hostid")})
        groups_by_host: dict[str, str] = {}
        if host_ids:
            hosts = client.call(
                "host.get",
                {"hostids": host_ids, "output": ["hostid"], "selectHostGroups": ["name"]},
            )
            for host in hosts or []:
                if not isinstance(host, dict) or not host.get("hostid"):
                    continue
                names = [
                    str(group.get("name") or "")
                    for group in host.get("hostgroups") or []
                    if isinstance(group, dict) and group.get("name")
                ]
                groups_by_host[str(host["hostid"])] = ", ".join(names)

        resolved_at_by_event: dict[str, int] = {}
        if method == "event.get":
            recovery_ids = sorted(
                {str(event["r_eventid"]) for event in events if _to_int(event.get("r_eventid"))}
            )
            if recovery_ids:
                recovery = client.call("event.get", {"eventids": recovery_ids, "output": ["eventid", "clock"]})
                resolved_at_by_event = {
                    str(item["eventid"]): _to_int(item.get("clock"))
                    for item in recovery or []
                    if isinstance(item, dict)
                }

        now = int(time.time())
        items: list[dict] = []
        for event in events:
            clock = _to_int(event.get("clock"))
            if method == "problem.get":
                resolved_at = _to_int(event.get("r_clock")) or None
            else:
                resolved_at = resolved_at_by_event.get(str(event.get("r_eventid")))
            ended = resolved_at or now
            host = host_by_trigger.get(str(event.get("objectid")), {})
            groups_list = [
                part.strip()
                for part in groups_by_host.get(str(host.get("hostid")), "").split(", ")
                if part.strip()
            ]
            items.append(
                {
                    "eventid": str(event.get("eventid", "")),
                    "name": str(event.get("name") or "").strip() or f"Проблема по триггеру #{event.get('objectid')}",
                    "severity": max(0, min(len(SEVERITY_KEYS) - 1, _to_int(event.get("severity")))),
                    "host": str(host.get("name") or host.get("host") or "—"),
                    "groups_list": groups_list,
                    "groups": ", ".join(groups_list),
                    "started_ts": clock,
                    "started_at": format_ts(clock, tz),
                    "resolved_ts": resolved_at,
                    "resolved_at": format_ts(resolved_at, tz) if resolved_at else None,
                    "duration_seconds": max(0, ended - clock),
                    "duration": format_duration(ended - clock),
                    "acknowledged": _to_int(event.get("acknowledged")) > 0,
                    "ack_message": _last_message(event.get("acknowledges")),
                    "opdata": str(event.get("opdata") or "").strip(),
                    "suppressed": _to_int(event.get("suppressed")) > 0,
                }
            )
        # Сначала серьёзнее, при равной серьёзности — новее.
        items.sort(key=lambda item: (-item["severity"], -item["started_ts"], -_to_int(item["eventid"])))
        return items, filtered_disabled

    def _text_report(self, problems: list[dict], tz: tzinfo, options: _Options, total: int, filtered_disabled: int = 0) -> str:
        if options.period == "custom":
            period_title = (
                f"(с {format_ts(options.period_from, tz)} по {format_ts(options.period_till, tz)}, включая решённые)"
            )
        else:
            period_title = PERIOD_TITLES[options.period]
        if not problems:
            if options.host:
                where = f"на хосте «{options.host_label}» "
            elif options.hostgroup:
                where = f"в группе «{options.hostgroup}» "
            else:
                where = "во всей инфраструктуре Zabbix "
            return f"✅ {where}{period_title} нет проблем." + (
                f" 🚫 Скрыто по отключённым триггерам/хостам: {filtered_disabled}." if filtered_disabled else ""
            )
        if options.host:
            scope_title = f"на хосте **{options.host_label}**"
        elif options.hostgroup:
            scope_title = f"в группе **{options.hostgroup}**"
        else:
            scope_title = "во всей инфраструктуре"
        return render_report(
            problems,
            scope_title=scope_title,
            period_title=period_title,
            historical=options.period != "current",
            group_by=options.group_by,
            total=total,
            limit=options.limit,
            timezone=str(tz),
            filtered_disabled=filtered_disabled,
        )

    def _payload(self, problems: list[dict], tz: tzinfo, options: _Options, total: int, filtered_disabled: int = 0) -> dict:
        def fmt(value: int | None) -> str | None:
            return format_ts(value, tz) if value is not None else None

        return build_payload(
            problems,
            host=options.host_label or None,
            # Хост приоритетнее группы — не показывать в scope фильтр, который не действовал.
            hostgroup=None if options.host else options.hostgroup or None,
            period=options.period,
            period_from=fmt(options.period_from),
            period_till=fmt(options.period_till),
            timezone=str(tz),
            total=total,
            filtered_disabled=filtered_disabled,
        )
