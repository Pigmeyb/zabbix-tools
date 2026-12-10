"""Минимальный клиент Zabbix API (JSON-RPC 2.0).

Единственная зависимость — requests, он уже входит в зависимости dify_plugin,
поэтому при установке плагина ничего докачивать не нужно.
"""

from __future__ import annotations

import time
from typing import Any

import requests

API_SCRIPT = "api_jsonrpc.php"
REQUEST_TIMEOUT = 15  # секунд, как в исходном инструменте для OpenWebUI

# Фрагменты текста ошибок Zabbix, означающие проблему с токеном, а не с запросом.
_AUTH_ERROR_MARKERS = ("not authorised", "unauthorized", "authoriz", "session terminated", "re-login", "not logged in")


class ZabbixApiError(Exception):
    """Ошибка обращения к Zabbix API: сеть, HTTP-статус или ошибка JSON-RPC."""


class ZabbixRpcError(ZabbixApiError):
    """Zabbix ответил ошибкой JSON-RPC; detail — текст ошибки сервера."""

    def __init__(self, method: str, detail: str) -> None:
        super().__init__(f"Zabbix API отклонил запрос {method}: {detail or 'ошибка без пояснения'}")
        self.detail = detail


def normalize_api_url(url: str) -> str:
    """Приводит адрес Zabbix к конечной точке API.

    Принимает и полный путь (…/api_jsonrpc.php), и адрес веб-интерфейса
    (http://host или https://host/zabbix/) — во втором случае путь API добавляется сам.
    """
    value = (url or "").strip().rstrip("/")
    if value and not value.lower().startswith(("http://", "https://")):
        value = "http://" + value
    if not value.lower().endswith("/" + API_SCRIPT):
        value += "/" + API_SCRIPT
    return value


def _parse_push_result(result: Any, key: str) -> str:
    """Возвращает itemid принятого значения или описывает отказ Zabbix.

    history.push отвечает response=success даже тогда, когда значение отклонено:
    результат по каждому значению лежит в data (itemid — принято, error — нет).
    """
    hint = (
        f"Проверьте, что на хосте есть активный элемент данных типа «Zabbix trapper» "
        f"с ключом «{key}» и у пользователя токена есть доступ к этому хосту."
    )
    if not isinstance(result, dict):
        raise ZabbixApiError(f"Zabbix вернул неожиданный ответ на history.push. {hint}")

    data = result.get("data")
    if result.get("response") == "failure":
        detail = data if isinstance(data, str) else ""
        raise ZabbixApiError(f"Zabbix не принял значение: {detail or 'отказ без пояснения'}. {hint}")
    # Старые версии Zabbix присылали текст ошибки прямо в data.
    if isinstance(data, str) and data.strip():
        raise ZabbixApiError(f"Zabbix не принял значение: {data.strip()}. {hint}")

    itemid: Any = None
    if isinstance(data, list) and data and isinstance(data[0], dict):
        entry = data[0]
        if entry.get("error"):
            raise ZabbixApiError(f"Zabbix не принял значение: {entry['error']}. {hint}")
        itemid = entry.get("itemid")
    elif isinstance(data, dict):
        # Zabbix < 7: data = {"itemids": ["123"]}.
        itemids = data.get("itemids")
        itemid = itemids[0] if isinstance(itemids, list) and itemids else None
    if itemid is None:
        raise ZabbixApiError(f"Zabbix не подтвердил приём значения. {hint}")
    return str(itemid)


class ZabbixClient:
    """Клиент Zabbix API: токен передаётся в заголовке Authorization (Bearer)."""

    def __init__(self, url: str, token: str, timeout: float = REQUEST_TIMEOUT) -> None:
        if not (url or "").strip():
            raise ZabbixApiError("Не задан адрес Zabbix API (zabbix_url).")
        if not (token or "").strip():
            raise ZabbixApiError("Не задан API-токен Zabbix (zabbix_api_token).")
        self.url = normalize_api_url(url)
        self.timeout = timeout
        self._token = token.strip()
        self._request_id = 0

    def call(self, method: str, params: Any) -> Any:
        """Вызывает метод API и возвращает поле result; любая ошибка — ZabbixApiError."""
        return self._request(method, params, with_auth=True)["result"]

    def check_token(self) -> dict:
        """Проверяет токен и возвращает данные пользователя Zabbix.

        На Zabbix 7.x `user.checkAuthentication` не принимает заголовок
        Authorization — токен нужно передать в параметрах запроса.
        """
        try:
            result = self._request("user.checkAuthentication", {"token": self._token}, with_auth=False)["result"]
        except ZabbixRpcError as error:
            raise ZabbixApiError(f"Zabbix не принял API-токен ({error.detail or 'ответ без пояснения'}).") from None
        if not isinstance(result, dict):
            raise ZabbixApiError("Zabbix не подтвердил действительность API-токена.")
        return result

    def push_history(self, host: str, key: str, value: str, clock: int | None = None) -> str:
        """Отправляет значение в trapper-элемент и возвращает itemid."""
        item = {"host": host, "key": key, "value": value, "clock": clock or int(time.time())}
        return _parse_push_result(self.call("history.push", [item]), key)

    def acknowledge_events(
        self,
        eventids: "list[str]",
        action: int,
        message: str = "",
        severity: int | None = None,
        suppress_until: int | None = None,
    ) -> "list[str]":
        """event.acknowledge: подтверждает/закрывает/меняет серьёзность/скрывает проблемы.

        action — битовая маска Zabbix: 1=закрыть, 2=подтвердить, 4=добавить сообщение,
        8=сменить серьёзность, 32=скрыть (Zabbix 6.2+, нужен suppress_until; 0 — бессрочно).
        Возвращает список id реально обновлённых событий (Zabbix отвечает
        «{"eventids": [...]}»; формат ответа разбираем устойчиво).
        """
        params: dict[str, Any] = {"eventids": [str(eventid) for eventid in eventids], "action": action}
        if message:
            params["message"] = message
        if severity is not None:
            params["severity"] = int(severity)
        if suppress_until is not None:
            params["suppress_until"] = int(suppress_until)
        result = self.call("event.acknowledge", params)
        if isinstance(result, dict):
            ids = result.get("eventids") or result.get("acknowledgeids") or []
            return [str(eventid) for eventid in ids] if isinstance(ids, list) else []
        if isinstance(result, list):
            return [str(eventid) for eventid in result]
        return []

    def _request(self, method: str, params: Any, with_auth: bool) -> dict:
        self._request_id += 1
        headers = {"Content-Type": "application/json-rpc"}
        if with_auth:
            headers["Authorization"] = f"Bearer {self._token}"
        payload = {"jsonrpc": "2.0", "method": method, "params": params, "id": self._request_id}
        try:
            response = requests.post(self.url, json=payload, headers=headers, timeout=self.timeout)
        except requests.Timeout:
            raise ZabbixApiError(f"Zabbix API не ответил за {self.timeout:g} с.") from None
        except requests.RequestException as error:
            raise ZabbixApiError(
                f"Нет связи с Zabbix API ({type(error).__name__}). "
                "Проверьте адрес в учётных данных плагина и сетевую доступность сервера."
            ) from None
        return self._parse_response(response, method)

    @staticmethod
    def _parse_response(response: requests.Response, method: str) -> dict:
        status = response.status_code
        if status == 404:
            raise ZabbixApiError(
                "Zabbix API не найден по указанному адресу (HTTP 404). "
                "Проверьте адрес: полный путь обычно заканчивается на /api_jsonrpc.php."
            )
        if status in (401, 403):
            raise ZabbixApiError(f"Zabbix отклонил доступ (HTTP {status}). Проверьте API-токен.")
        if status >= 400:
            raise ZabbixApiError(f"Zabbix API вернул HTTP {status}.")
        try:
            body = response.json()
        except ValueError:
            raise ZabbixApiError(
                "Zabbix API вернул не JSON. Похоже, в адресе указана страница веб-интерфейса, "
                "а не конечная точка API (…/api_jsonrpc.php)."
            ) from None
        if not isinstance(body, dict) or not ("result" in body or "error" in body):
            raise ZabbixApiError(f"Zabbix API вернул неожиданный ответ на {method}.")
        error = body.get("error")
        if isinstance(error, dict):
            raise _describe_api_error(method, error)
        return body


def _describe_api_error(method: str, error: dict) -> ZabbixApiError:
    message = str(error.get("message") or "").strip().rstrip(".")
    data = error.get("data")
    detail = "" if data in (None, "", []) else str(data)
    text = ": ".join(part for part in (message, detail) if part)
    if any(marker in text.lower() for marker in _AUTH_ERROR_MARKERS):
        return ZabbixApiError("Zabbix не принял API-токен: он неверный, просрочен или отозван.")
    return ZabbixRpcError(method, text)
