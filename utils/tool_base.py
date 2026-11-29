"""Общая часть инструментов плагина: подключение к Zabbix и единый формат ошибок.

Это примесь, а не наследник Tool: загрузчик SDK требует ровно один класс-наследник
Tool в файле инструмента, и импортированный базовый класс нарушил бы это правило.
"""

from __future__ import annotations

from collections.abc import Generator
from typing import TYPE_CHECKING, Any

from utils.time_utils import resolve_timezone
from utils.zabbix_api import ZabbixClient, ZabbixApiError

if TYPE_CHECKING:
    from datetime import tzinfo

    from dify_plugin.entities.tool import ToolInvokeMessage, ToolRuntime

UNEXPECTED_ERROR = "внутренняя ошибка инструмента, подробности — в логах plugin_daemon."


def text(value: Any) -> str:
    """Строковый параметр → строка без крайних пробелов (None → '')."""
    return "" if value is None else str(value).strip()


class ZabbixToolMixin:
    runtime: "ToolRuntime"

    def _connect(self) -> "tuple[ZabbixClient, tzinfo]":
        """Создаёт клиент из учётных данных провайдера и возвращает его с часовым поясом."""
        credentials: dict[str, Any] = self.runtime.credentials or {}
        client = ZabbixClient(credentials.get("zabbix_url"), credentials.get("zabbix_api_token"))
        return client, resolve_timezone(credentials.get("timezone"))

    def _failure(self, message: str) -> "Generator[ToolInvokeMessage]":
        """Ошибку возвращаем и текстом (для модели и пользователя), и JSON (для workflow)."""
        yield self.create_text_message(f"❌ {message}")
        yield self.create_json_message({"success": False, "error": message})
