"""Инструмент send_zabbix_event: отправка значения в trapper-элемент Zabbix."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Generator
from typing import Any

from dify_plugin import Tool
from dify_plugin.entities.tool import ToolInvokeMessage

from utils.time_utils import format_ts
from utils.tool_base import UNEXPECTED_ERROR, ZabbixToolMixin, text
from utils.zabbix_api import ZabbixApiError

logger = logging.getLogger(__name__)


def _value_text(value: Any) -> str:
    """Текст значения: словари и списки уходят в Zabbix как JSON."""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else str(value)


class SendZabbixEventTool(ZabbixToolMixin, Tool):
    def _invoke(self, tool_parameters: dict[str, Any]) -> Generator[ToolInvokeMessage, None, None]:
        try:
            host = text(tool_parameters.get("host"))
            key = text(tool_parameters.get("key"))
            value = _value_text(tool_parameters.get("value"))
            if not host:
                raise ValueError("Не указан host — техническое имя хоста в Zabbix.")
            if not key:
                raise ValueError("Не указан key — ключ элемента данных типа «Zabbix trapper».")
            if not value.strip():
                raise ValueError("Не указан value — текст отправляемого события.")
            client, tz = self._connect()
            clock = int(time.time())
            itemid = client.push_history(host, key, value, clock=clock)
        except (ZabbixApiError, ValueError) as error:
            yield from self._failure(f"Событие не отправлено в Zabbix: {error}")
            return
        except Exception:
            logger.exception("send_zabbix_event: непредвиденная ошибка")
            yield from self._failure(UNEXPECTED_ERROR)
            return

        sent_at = format_ts(clock, tz)
        yield self.create_text_message(
            f"✅ Событие отправлено в Zabbix: хост «{host}», ключ «{key}», время {sent_at}. "
            f"Zabbix принял значение (itemid {itemid})."
        )
        yield self.create_json_message(
            {
                "success": True,
                "host": host,
                "key": key,
                "value": value,
                "clock": clock,
                "time": sent_at,
                "itemid": itemid,
            }
        )
