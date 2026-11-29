"""Провайдер инструментов Zabbix: проверка учётных данных при авторизации плагина в Dify."""

from __future__ import annotations

from typing import Any

from dify_plugin import ToolProvider
from dify_plugin.errors.tool import ToolProviderCredentialValidationError

from utils.time_utils import resolve_timezone
from utils.zabbix_api import ZabbixApiError, ZabbixClient


class ZabbixToolsProvider(ToolProvider):
    def _validate_credentials(self, credentials: dict[str, Any]) -> None:
        """Проверяет адрес, токен и часовой пояс, а также что у пользователя есть доступ к хостам."""
        try:
            resolve_timezone(credentials.get("timezone"))
        except ValueError as error:
            raise ToolProviderCredentialValidationError(str(error)) from None

        try:
            client = ZabbixClient(credentials.get("zabbix_url"), credentials.get("zabbix_api_token"))
            client.check_token()
            visible_hosts = str(client.call("host.get", {"output": ["hostid"], "countOutput": True})).strip()
        except ZabbixApiError as error:
            raise ToolProviderCredentialValidationError(str(error)) from None

        if not visible_hosts.isdigit() or int(visible_hosts) == 0:
            raise ToolProviderCredentialValidationError(
                "Токен действителен, но пользователь не видит ни одного хоста, поэтому инструменты "
                "всегда будут отвечать, что проблем нет. Выдайте группе пользователя права Read "
                "на группы хостов в Zabbix и повторите авторизацию."
            )
