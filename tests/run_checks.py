"""Локальная проверка плагина Zabbix Tools без сервера Dify.

Плагин запускается тем же путём, что и в демоне Dify: рабочая папка — корень плагина,
PluginRegistration читает manifest/provider/tools и загружает классы, PluginExecutor
вызывает инструменты. Zabbix подменяется мок-сервером JSON-RPC, повторяющим поведение 7.4.

    python run_checks.py <корень плагина> [--real <api_url> <файл исходника OpenWebUI>]

Нужен Python 3.12 с пакетами dify_plugin и tzdata. В режиме --real выполняются только
чтение проблем и проверка токена; send_zabbix_event на реальный сервер не вызывается.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from zoneinfo import ZoneInfo

PROVIDER = "zabbix_tools"
GOOD = {"zabbix_url": "will-be-set", "zabbix_api_token": "good-token", "timezone": "Europe/Moscow"}

PROBLEM_OUTPUT = {"eventid", "objectid", "name", "severity", "clock", "ns", "r_clock", "acknowledged", "suppressed", "opdata"}
EVENT_OUTPUT = {
    "eventid", "source", "object", "objectid", "clock", "value", "acknowledged", "ns", "name",
    "severity", "r_eventid", "c_eventid", "correlationid", "userid", "cause_eventid", "opdata", "suppressed", "urls",
}
ACK_FIELDS = {"acknowledgeid", "userid", "clock", "message", "action", "old_severity", "new_severity", "suppress_until", "taskid"}


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


class FakeZabbix:
    """Данные и правила ответов Zabbix 7.4 (включая отказы на неверные параметры)."""

    def __init__(self) -> None:
        self.now = int(time.time())
        self.token = "good-token"
        self.visible_hosts = True
        self.auth_error_mode = "rpc"  # rpc | http401
        self.override: dict[str, Any] = {}
        self.calls: list[dict[str, Any]] = []
        self.paths: list[str] = []
        self.pushed: list[dict[str, Any]] = []
        self.acks: list[dict[str, Any]] = []
        h = self.now
        self.hosts = [
            {"hostid": "101", "host": "K601-FS02", "name": "K601-FS02 (Файловый сервер)", "groups": ["1"],
             "items": {"dify.event": ("5001", True), "disabled.item": ("5002", False)}},
            {"hostid": "102", "host": "K601-DB01", "name": "K601-DB01", "groups": ["1", "2"], "items": {}},
            {"hostid": "103", "host": "K601-AP07", "name": "Точка доступа K601-AP07", "groups": ["2"], "items": {}},
        ]
        self.groups = [{"groupid": "1", "name": "Linux servers"}, {"groupid": "2", "name": "Discovered hosts"}]
        self.triggers = {
            "201": {"triggerid": "201", "description": "Disk space is critically low (used > {$DISK.CRIT}%)", "hosts": ["101"]},
            "202": {"triggerid": "202", "description": "High CPU utilization (over {$CPU.UTIL.CRIT} for 1m)", "hosts": ["101"]},
            "203": {"triggerid": "203", "description": "Zabbix agent is not available (for 3m)", "hosts": ["102"]},
            "204": {"triggerid": "204", "description": "Interface ether1(): Link down", "hosts": ["103"]},
            "205": {"triggerid": "205", "description": "Service down", "hosts": ["102"]},
            "206": {"triggerid": "206", "description": "Old noise problem", "hosts": ["102"], "enabled": False},
        }
        self.events: list[dict[str, Any]] = []

        def problem(eid: int, trigger: str, name: str, severity: int, clock: int, resolved_after: int | None = None, **extra: Any) -> None:
            event = {
                "eventid": str(eid), "source": 0, "object": 0, "objectid": trigger, "value": 1, "name": name,
                "severity": str(severity), "clock": str(clock), "ns": "100000000", "acknowledged": "0",
                "suppressed": "0", "opdata": "", "acknowledges": [], "r_clock": "0", "r_eventid": "0", **extra,
            }
            if resolved_after is not None:
                event["r_clock"], event["r_eventid"] = str(clock + resolved_after), str(eid + 1000)
                self.events.append({
                    "eventid": str(eid + 1000), "source": 0, "object": 0, "objectid": trigger, "value": 0,
                    "clock": str(clock + resolved_after), "ns": "0", "r_eventid": "0",
                })
            self.events.append(event)

        # Активные проблемы.
        problem(1001, "201", "Disk space is critically low (used > 90%)", 4, h - 7200, acknowledged="1",
                opdata="Space used: 108.38 GB of 119.4 GB (90.7758 %)",
                acknowledges=[{"clock": str(h - 7000), "message": "Посмотрел, чиню", "action": "12", "userid": "1"},
                              {"clock": str(h - 7100), "message": "Принято", "action": "12", "userid": "2"}])
        problem(1002, "203", "Zabbix agent is not available (for 3m)", 5, h - 259200)
        problem(1003, "204", "Interface ether1(): Link down", 2, h - 300, opdata="Current state: down (2)")
        problem(1004, "202", "High CPU utilization (over 90% for 1m)", 3, h - 1800, suppressed="1")
        problem(1005, "205", "Service down", 4, h - 600)
        # Недавно решённая: попадает в problem.get только с recent=true.
        problem(1006, "204", "Interface ether1(): Link down", 3, h - 2400, resolved_after=2280)
        # Давние решённые: доступны только через event.get.
        problem(1007, "203", "Zabbix agent is not available (for 3m)", 5, h - 262800, resolved_after=7200)
        problem(1008, "201", "Disk space is critically low (used > 90%)", 4, h - 72000, resolved_after=1500,
                acknowledged="1", acknowledges=[{"clock": str(h - 70600), "message": "Помог перезапуск", "action": "12", "userid": "1"}])
        problem(1009, "202", "High CPU utilization (over 90% for 1m)", 1, h - 864000, resolved_after=3600)
        # Проблема отключённого триггера: Zabbix API её возвращает, плагин должен отфильтровать.
        problem(1011, "206", "Old noise problem", 2, h - 900)
        # Внутреннее событие (не триггер) — в отчёт попадать не должно.
        self.events.append({"eventid": "1010", "source": 3, "object": 2, "objectid": "9001", "value": 1,
                            "name": "Item is not supported", "severity": "1", "clock": str(h - 600), "ns": "0",
                            "r_clock": "0", "r_eventid": "0", "acknowledged": "0", "suppressed": "0", "opdata": ""})

    # ---- Zabbix API ---------------------------------------------------------------------
    def hostids_for(self, event: dict[str, Any]) -> set[str]:
        trigger = self.triggers.get(str(event["objectid"]))
        return set(trigger["hosts"]) if trigger else set()

    def scoped(self, event: dict[str, Any], params: dict[str, Any], *, allow_resolved: bool) -> bool:
        if event["value"] != 1 or event["source"] != 0 or event["object"] != 0:
            return False
        if not allow_resolved and event["r_clock"] != "0":
            return False
        clock = int(event["clock"])
        if "time_from" in params and clock < int(params["time_from"]):
            return False
        if "time_till" in params and clock > int(params["time_till"]):
            return False
        if "severities" in params and int(event["severity"]) not in [int(s) for s in params["severities"]]:
            return False
        hostids = self.hostids_for(event)
        if "hostids" in params and not hostids & {str(x) for x in params["hostids"]}:
            return False
        if "groupids" in params:
            allowed = {host["hostid"] for host in self.hosts if set(host["groups"]) & {str(g) for g in params["groupids"]}}
            if not hostids & allowed:
                return False
        if params.get("acknowledged") is not None and (event["acknowledged"] != "0") != bool(params["acknowledged"]):
            return False
        if "suppressed" in params and (event["suppressed"] != "0") != bool(params["suppressed"]):
            return False
        return True

    def project(self, event: dict[str, Any], params: dict[str, Any], allowed: set[str], problem_view: bool) -> dict[str, Any]:
        output = params.get("output", [])
        if output in ("extend", ["extend"]):
            output = allowed
        for field in output:
            if field not in allowed:
                raise RpcError(-32602, "Invalid params.", f'Invalid parameter "/output/{output.index(field)}": value must be one of {sorted(allowed)}')
        item = {field: event[field] for field in output if field in event}
        if "selectAcknowledges" in params:
            fields = params["selectAcknowledges"]
            if fields != "extend":
                for field in fields:
                    if field not in ACK_FIELDS:
                        raise RpcError(-32602, "Invalid params.", f'Invalid parameter "/selectAcknowledges/{fields.index(field)}": value must be one of {sorted(ACK_FIELDS)}')
            item["acknowledges"] = [
                {k: v for k, v in ack.items() if fields == "extend" or k in fields} for ack in event.get("acknowledges", [])
            ]
        if "selectHosts" in params:
            fields = params["selectHosts"] if isinstance(params["selectHosts"], list) else ["hostid", "host", "name"]
            host_ids = self.hostids_for(event)
            item["hosts"] = [
                {field: str(host.get(field, "")) for field in fields}
                for host in self.hosts
                if host["hostid"] in host_ids
            ]
        return item

    def dispatch(self, method: str, params: Any) -> Any:
        if method in self.override:
            reply = self.override[method]
            if isinstance(reply, RpcError):
                raise reply
            return reply

        if method == "apiinfo.version":
            return "7.4.12"

        if method == "user.checkAuthentication":
            if params.get("token") != self.token:
                raise RpcError(-32602, "Invalid params.", "Session ID or token is incorrect.")
            return {"userid": "4", "username": "agent", "name": "Dify", "surname": "Agent", "roleid": "2", "timezone": "Europe/Moscow"}

        if method == "host.get":
            hosts = [host for host in self.hosts if self.visible_hosts]
            for field, values in (params.get("filter") or {}).items():
                wanted = {str(v).lower() for v in values}
                hosts = [host for host in hosts if str(host.get(field, "")).lower() in wanted]
            if params.get("countOutput"):
                return str(len(hosts))
            result = [{k: host[k] for k in params.get("output", ["hostid"]) if k != "extend"} for host in hosts]
            if params.get("selectHostGroups"):
                names = {group["groupid"]: group["name"] for group in self.groups}
                for entry, host in zip(result, hosts):
                    entry["hostgroups"] = [{"groupid": g, "name": names.get(g, g)} for g in host.get("groups", [])]
            return result

        if method == "hostgroup.get":
            groups = [group for group in self.groups if self.visible_hosts]
            for field, values in (params.get("filter") or {}).items():
                wanted = {str(v) for v in values}
                groups = [group for group in groups if str(group.get(field, "")) in wanted]
            return [{k: group[k] for k in params.get("output", ["groupid"]) if k != "extend"} for group in groups]

        if method in ("problem.get", "event.get"):
            problem_view = method == "problem.get"
            if problem_view and "selectHosts" in params:
                # Как на реальном сервере: selectHosts поддерживается только event.get.
                raise RpcError(-32602, "Invalid params.", 'Unexpected parameter "/selectHosts".')
            if not problem_view:
                for forbidden in ("recent", "problem_from", "problem_till"):
                    if forbidden in params:
                        raise RpcError(-32602, "Invalid params.", f'Unexpected parameter "/{forbidden}".')
            if params.get("sortfield") not in (None, ["eventid"]):
                raise RpcError(-32602, "Invalid params.", 'Invalid parameter "/sortfield/1": value must be "eventid".')
            allowed = PROBLEM_OUTPUT if problem_view else EVENT_OUTPUT
            if "eventids" in params:
                chosen = [event for event in self.events if event["eventid"] in {str(x) for x in params["eventids"]}]
            else:
                recent = params.get("recent") if problem_view else False
                horizon = self.now - 600 if recent else None
                chosen = [
                    event for event in self.events
                    if self.scoped(event, params, allow_resolved=not problem_view or bool(recent))
                    and (horizon is None or event["r_clock"] == "0" or int(event["r_clock"]) >= horizon)
                ]
                if problem_view and not self.visible_hosts:
                    chosen = []
            if params.get("countOutput"):
                return str(len(chosen))
            chosen.sort(key=lambda event: int(event["eventid"]), reverse=True)
            chosen = chosen[: int(params.get("limit", 0)) or None]
            view = [dict(event, r_clock="0") if not problem_view else event for event in chosen]
            return [self.project(event, params, allowed, problem_view) for event in view]

        if method == "trigger.get":
            ids = {str(x) for x in params.get("triggerids", [])}
            return [
                {"triggerid": trigger["triggerid"], "description": trigger["description"],
                 "hosts": [{k: host[k] for k in params["selectHosts"]} for host in self.hosts if host["hostid"] in trigger["hosts"]]}
                for tid, trigger in self.triggers.items()
                if tid in ids and (not params.get("monitored") or trigger.get("enabled", True))
            ]

        if method == "event.acknowledge":
            ids = {str(x) for x in params.get("eventids", [])}
            action = int(params.get("action", 0) or 0)
            if not ids:
                raise RpcError(-32602, "Invalid params.", 'Missing parameter "/eventids".')
            if action & 1 and action & 32:
                raise RpcError(-32602, "Invalid params.", 'Invalid parameter "/action": close and suppress conflict.')
            if action & 4 and not str(params.get("message", "")).strip():
                raise RpcError(-32602, "Invalid params.", 'Invalid parameter "/message": cannot be empty.')
            if action & 32 and "suppress_until" not in params:
                raise RpcError(-32602, "Invalid params.", 'Missing parameter "/suppress_until".')
            found = [
                event for event in self.events
                if event["eventid"] in ids and event["source"] == 0 and event["value"] == 1 and event["r_clock"] == "0"
            ]
            if len(found) != len(ids):
                raise RpcError(-32602, "Invalid params.", "No permissions to referred object or it does not exist!")
            for event in found:
                self.acks.append(
                    {"eventid": event["eventid"], "action": action, "message": params.get("message", ""),
                     "severity": params.get("severity"), "suppress_until": params.get("suppress_until")}
                )
                if action & 2:  # acknowledge
                    event["acknowledged"] = "1"
                if action & 8:  # смена серьёзности
                    event["severity"] = str(params.get("severity", event["severity"]))
                if action & 32:  # suppress
                    event["suppressed"] = "1"
                if action & 1:  # close
                    event["r_clock"] = str(self.now)
            return {"eventids": [event["eventid"] for event in found]}

        if method == "history.push":
            data = []
            for item in params:
                self.pushed.append(item)
                host = next((host for host in self.hosts if host["host"] == item["host"] and self.visible_hosts), None)
                entry = host["items"].get(item["key"]) if host else None
                if not entry:
                    data.append({"error": "No permissions to referred object or it does not exist."})
                elif not entry[1]:
                    data.append({"itemid": entry[0], "error": "Item is disabled."})
                else:
                    data.append({"itemid": entry[0]})
            return {"response": "success", "data": data}

        raise RpcError(-32601, "Method not found.", f"The method \"{method}\" does not exist.")

    def handle(self, method: str, params: Any, has_auth: bool, bearer: str | None) -> dict[str, Any]:
        self.calls.append({"method": method, "params": params})
        try:
            if method != "user.checkAuthentication" and method != "apiinfo.version":
                if not has_auth:
                    raise RpcError(-32602, "Not authorised.", [])
                if bearer != self.token:
                    if self.auth_error_mode == "http401":
                        return {"__http__": 401}
                    raise RpcError(-32602, "Not authorised.", [])
            result = self.dispatch(method, params)
        except RpcError as error:
            return {"jsonrpc": "2.0", "error": {"code": error.code, "message": error.message, "data": error.data}, "id": 0}
        return {"jsonrpc": "2.0", "result": result, "id": 0}


def serve(fake: FakeZabbix, *, mode: str = "api") -> ThreadingHTTPServer:
    """mode: api — обычный Zabbix; html — по любому пути отдаёт страницу фронтенда; 404 — везде Not Found."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 — имя метода http.server
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            fake.paths.append(self.path)
            if mode != "api" or not self.path.endswith("/api_jsonrpc.php"):
                payload = b"<html><head><title>Zabbix</title></head><body>frontend</body></html>"
                self.send_response(200 if mode == "html" else 404)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(payload)
                return
            auth = self.headers.get("Authorization", "")
            reply = fake.handle(body.get("method", ""), body.get("params", {}), bool(auth), auth.removeprefix("Bearer "))
            if "__http__" in reply:
                self.send_response(reply["__http__"])
                payload = b""
            else:
                self.send_response(200)
                payload = json.dumps(reply).encode("utf-8")
            self.send_header("Content-Type", "application/json-rpc")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ---- Проверки ----------------------------------------------------------------------------
class Checks:
    def __init__(self) -> None:
        self.passed = 0
        self.failures: list[str] = []

    def that(self, condition: bool, label: str) -> None:
        if condition:
            self.passed += 1
        else:
            self.failures.append(label)
            print(f"  FAIL  {label}")

    def eq(self, actual: Any, expected: Any, label: str) -> None:
        self.that(actual == expected, f"{label}: ожидалось {expected!r}, получено {actual!r}")

    def has(self, haystack: str, needle: str, label: str) -> None:
        self.that(needle in haystack, f"{label}: нет фрагмента {needle!r}")

    def lacks(self, haystack: str, needle: str, label: str) -> None:
        self.that(needle not in haystack, f"{label}: не должно быть фрагмента {needle!r}")


def msk(clock: int) -> str:
    return datetime.fromtimestamp(clock, ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d %H:%M:%S")


def free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("plugin_root")
    parser.add_argument("--real", nargs=2, metavar=("API_URL", "OPENWEBUI_SOURCE"))
    parser.add_argument("--show", action="store_true", help="печатать примеры отчётов")
    args = parser.parse_args()

    sys.stdout.reconfigure(encoding="utf-8")
    plugin_root = os.path.abspath(args.plugin_root)
    # Как в демоне: `python -m main` из корня плагина — рабочая папка первой в sys.path.
    os.chdir(plugin_root)
    sys.path.insert(0, plugin_root)

    import yaml
    from dify_plugin import DifyPluginEnv
    from dify_plugin.core.entities.plugin.request import ToolInvokeRequest, ToolValidateCredentialsRequest
    from dify_plugin.core.plugin_executor import PluginExecutor
    from dify_plugin.core.plugin_registration import PluginRegistration
    from dify_plugin.core.runtime import Session
    from dify_plugin.errors.tool import ToolProviderCredentialValidationError

    import requests

    import utils.zabbix_api as api_module

    check = Checks()
    import dify_plugin
    from importlib.metadata import version

    print("Python:", sys.version.split()[0], "| dify_plugin:", version("dify-plugin"), "|", os.path.dirname(dify_plugin.__file__))

    # ---- 1. Регистрация плагина тем же кодом, что стартует его в демоне ------------------
    print("\n[1] Регистрация плагина (PluginRegistration)")
    config = DifyPluginEnv()
    registration = PluginRegistration(config)
    executor = PluginExecutor(config, registration)
    session = Session.empty_session()
    check.eq(sorted(registration.tools_mapping), [PROVIDER], "провайдер")
    provider_config, provider_cls, tools = registration.tools_mapping[PROVIDER]
    check.eq(sorted(tools), ["get_zabbix_problems", "send_zabbix_event", "update_zabbix_problems"], "инструменты")
    check.that(any(asset.filename == "icon.svg" for asset in registration.files), "_assets/icon.svg загружен")
    check.eq(sorted(cred.name for cred in provider_config.credentials_schema), sorted(["zabbix_api_token", "zabbix_url", "timezone"]), "поля credentials")
    check.eq(next(c.default for c in provider_config.credentials_schema if c.name == "timezone"), "Europe/Moscow", "часовой пояс по умолчанию")
    # Загрузчик SDK выполняет файлы инструментов и провайдера, не попадая в sys.modules.
    # Всё, что разрешает имена через sys.modules (dataclasses со строковыми аннотациями,
    # pydantic с forward-ссылками), в этих файлах падает при старте плагина в Dify.
    check.that(not any(name.startswith(("tools.", "provider.")) for name in sys.modules), "модули инструментов не попадают в sys.modules — стенд их не импортировал заранее")

    # ---- 2. Правила упаковки и манифеста, как в Go-коде демона ---------------------------
    print("\n[2] Манифест и YAML по правилам демона")
    manifest = yaml.safe_load(open("manifest.yaml", encoding="utf-8"))
    check.that(re.fullmatch(r"[a-z0-9_-]{1,64}", manifest["author"]) is not None, "author: ^[a-z0-9_-]{1,64}$")
    check.that(re.fullmatch(r"[a-z0-9_-]{1,128}", manifest["name"]) is not None, "name: ^[a-z0-9_-]{1,128}$")
    check.that(re.fullmatch(r"\d{1,4}(\.\d{1,4}){2}(-\w{1,16})?", manifest["version"]) is not None, "version: x.y.z")
    check.that(re.fullmatch(r"\d{1,4}(\.\d{1,4}){2}(-\w{1,16})?", manifest["meta"]["version"]) is not None, "meta.version: x.y.z")
    check.eq(manifest["type"], "plugin", "type")
    check.eq(manifest["meta"]["runner"], {"language": "python", "version": "3.12", "entrypoint": "main"}, "meta.runner")
    check.that(isinstance(manifest["resource"]["memory"], int), "resource.memory: int")
    check.eq(manifest["plugins"]["tools"], ["provider/zabbix_tools.yaml"], "plugins.tools")
    check.that(os.path.exists("main.py") and os.path.exists("README.md") and os.path.exists("requirements.txt"), "main.py, README.md, requirements.txt")
    check.that(os.path.exists(os.path.join("_assets", manifest["icon"])), "иконка плагина лежит в _assets")
    assets = {f.filename for f in registration.files}
    check.that(provider_config.identity.icon in assets, "иконка провайдера лежит в _assets")
    check.that(provider_config.identity.author == manifest["author"], "author одинаков в manifest и provider")

    def i18n_ok(value: Any, label: str) -> None:
        value = value.to_dict() if hasattr(value, "to_dict") else value
        check.that(bool(value.get("en_US")) and len(value["en_US"]) < 1024, f"{label}.en_US: непустой, < 1024 символов")

    i18n_ok(manifest["label"], "manifest.label")
    i18n_ok(manifest["description"], "manifest.description")
    i18n_ok(provider_config.identity.label, "provider.identity.label")
    i18n_ok(provider_config.identity.description, "provider.identity.description")
    for tool_name, (tool_config, tool_cls) in tools.items():
        check.that(re.fullmatch(r"[a-zA-Z0-9_-]+", tool_config.identity.name) is not None, f"{tool_name}: identity.name")
        check.eq(tool_config.identity.author, manifest["author"], f"{tool_name}: author")
        check.that(bool(tool_config.description.llm.strip()), f"{tool_name}: description.llm")
        for parameter in tool_config.parameters:
            i18n_ok(parameter.label.model_dump(by_alias=True), f"{tool_name}.{parameter.name}: label")
            i18n_ok(parameter.human_description.model_dump(by_alias=True), f"{tool_name}.{parameter.name}: human_description")
            check.that(parameter.form.value in ("llm", "form", "schema"), f"{tool_name}.{parameter.name}: form")
            values = [option.value for option in parameter.options or []]
            if values:
                check.that(str(parameter.default) in values, f"{tool_name}.{parameter.name}: default из options")
    params = {p.name: p for p in tools["get_zabbix_problems"][0].parameters}
    check.eq([o.value for o in params["time_period"].options], ["current", "last_24h", "last_7d", "last_30d", "custom"], "time_period: варианты")
    check.eq([o.value for o in params["group_by"].options], ["host", "severity", "none"], "group_by: варианты")

    # ---- 3. Инструменты на мок-сервере Zabbix --------------------------------------------
    fake = FakeZabbix()
    server = serve(fake)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    creds = {**GOOD, "zabbix_url": base + "/zabbix"}  # без api_jsonrpc.php — путь должен добавиться сам

    def invoke(tool: str, params: dict[str, Any], credentials: dict[str, Any] = creds) -> tuple[str, Any]:
        # include_json=True по умолчанию: существующие проверки смотрят JSON-выход;
        # поведение по умолчанию (без JSON) проверяется отдельным кейсом ниже.
        fake.calls.clear()
        request = ToolInvokeRequest(user_id="checks", provider=PROVIDER, tool=tool, credentials=dict(credentials), tool_parameters={**params, "include_json": True})
        messages = list(executor.invoke_tool(session, request))
        text = "\n".join(m.message.text for m in messages if m.type.name == "TEXT")
        data = next((m.message.json_object for m in reversed(messages) if m.type.name == "JSON"), None)
        return text, data

    def validate(credentials: dict[str, Any]) -> str:
        try:
            executor.validate_tool_provider_credentials(
                session, ToolValidateCredentialsRequest(user_id="checks", provider=PROVIDER, credentials=credentials)
            )
            return ""
        except ToolProviderCredentialValidationError as error:
            return str(error)

    def calls_of(method: str) -> list[dict[str, Any]]:
        return [call["params"] for call in fake.calls if call["method"] == method]

    def failed(text: str, data: Any, label: str) -> None:
        check.that(text.startswith("❌ "), f"{label}: текст начинается с ❌")
        check.that(isinstance(data, dict) and data.get("success") is False and data.get("error"), f"{label}: JSON {{success: false, error}}")

    print("\n[3] Активные проблемы")
    text, data = invoke("get_zabbix_problems", {})
    h = fake.now
    check.eq(fake.paths[0], "/zabbix/api_jsonrpc.php", "адрес API дополнен до api_jsonrpc.php")
    check.eq([p["name"] for p in data["problems"]], [
        "Zabbix agent is not available (for 3m)", "Service down", "Disk space is critically low (used > 90%)",
        "High CPU utilization (over 90% for 1m)", "Interface ether1(): Link down",
    ], "порядок: серьёзнее, при равной серьёзности — новые (A5 раньше A1)")
    check.eq((data["total"], data["active"], data["resolved"], data["shown"]), (5, 5, 0, 5), "счётчики")
    check.eq(data["by_severity"], {"disaster": 1, "high": 2, "average": 1, "warning": 1}, "by_severity")
    check.eq(data["by_host"], {"K601-DB01": 2, "K601-FS02 (Файловый сервер)": 2, "Точка доступа K601-AP07": 1}, "by_host")
    check.eq(data["problems"][2]["started_at"], msk(h - 7200), "время в Europe/Moscow")
    check.eq(data["problems"][2]["ack_message"], "Посмотрел, чиню", "последний комментарий (по clock)")
    check.eq(data["problems"][3]["suppressed"], True, "suppressed")
    check.that(data["problems"][1]["duration"] in ("10 мин 0 с", "10 мин 1 с"), "длительность активной ≈ 10 мин")
    check.has(text, "🔎 Проблемы во всей инфраструктуре (активные): найдено: 5 проблем. Часовой пояс: Europe/Moscow.", "заголовок")
    check.has(text, "### 🖥️ K601-DB01 (2 проблемы)", "группа хоста: 2 проблемы")
    check.has(text, "### 🖥️ K601-FS02 (Файловый сервер) (2 проблемы)", "видимое имя хоста")
    check.has(text, "### 🖥️ Точка доступа K601-AP07 (1 проблема)", "1 проблема")
    check.that(text.index("K601-DB01") < text.index("K601-FS02"), "хосты: сначала с более серьёзной проблемой")
    check.has(text, "• Комментарий: Посмотрел, чиню", "комментарий")
    check.has(text, "⏸ подавлено обслуживанием", "признак подавления")
    check.has(text, "• Оперативные данные: Space used: 108.38 GB of 119.4 GB (90.7758 %)", "opdata")
    check.lacks(text, "{$", "имена проблем без макросов")
    check.lacks(text, "Статус:", "в активных нет статуса")
    check.lacks(text, "Решена", "недавно решённой (R1) нет в активных")
    check.lacks(text, "Item is not supported", "внутреннее событие не попадает в отчёт")
    check.lacks(text, "• Хост: ", "при группировке по хостам строка «Хост» не дублируется")
    check.that(all("recent" not in call for call in calls_of("problem.get")), "recent не передаётся в problem.get")
    check.eq(len(calls_of("trigger.get")), 1, "trigger.get вызван один раз")
    check.eq(data["problems"][2]["groups"], ["Linux servers"], "группы в JSON: K601-FS02")
    check.eq(data["problems"][0]["groups"], ["Linux servers", "Discovered hosts"], "группы в JSON: K601-DB01, две группы")
    check.has(text, "• Группы: Linux servers", "группы в текстовом отчёте")
    check.that(any(call.get("selectHostGroups") for call in calls_of("host.get")), "host.get с selectHostGroups вызван для обогащения")
    # Поведение по умолчанию: без include_json JSON-сообщения в ответе нет.
    # (отдельный вызов после проверки счётчиков: он добавит свои trigger.get/problem.get)
    default_messages = list(executor.invoke_tool(session, ToolInvokeRequest(user_id="checks", provider=PROVIDER, tool="get_zabbix_problems", credentials=dict(creds), tool_parameters={})))
    check.that(not any(m.type.name == "JSON" for m in default_messages), "include_json по умолчанию выключен: JSON в ответе нет")
    check.that(any(m.type.name == "TEXT" for m in default_messages), "include_json по умолчанию: текстовый отчёт есть")
    # Проблемы отключённых триггеров/хостов скрыты, число раскрыто в отчёте.
    check.eq(data["filtered_disabled"], 1, "проблема отключённого триггера скрыта, счётчик")
    check.has(text, "🚫 Скрыто по отключённым триггерам/хостам: 1", "примечание о скрытых в текстовом отчёте")
    check.lacks(text, "Old noise problem", "проблема отключённого триггера не в отчёте")
    if args.show:
        print("\n" + text + "\n")

    print("\n[4] Лимит: самые серьёзные, честное общее число")
    text, data = invoke("get_zabbix_problems", {"limit": "2"})
    check.eq([p["severity"] for p in data["problems"]], ["disaster", "high"], "limit=2 (строкой): disaster + самый новый high")
    check.eq((data["total"], data["shown"]), (6, 2), "total из countOutput, shown=2")
    check.has(text, "найдено: 6 проблем, показано: 2 самых серьёзных (limit=2)", "заголовок с лимитом")
    check.has(text, "⚠️ Отчёт неполный: за пределами limit осталось 4", "предупреждение о неполноте")
    check.has(text, "Сводка по серьёзности (по показанным)", "сводка помечена как неполная")
    text, data = invoke("get_zabbix_problems", {"limit": 3.0})
    check.eq([p["severity"] for p in data["problems"]], ["disaster", "high", "high"], "limit=3.0 (числом)")
    _, data = invoke("get_zabbix_problems", {"limit": 8})
    check.eq((data["total"], data["shown"]), (5, 5), "limit 8 > числа проблем: обрезки нет, скрытая отфильтрована")
    check.eq(data["filtered_disabled"], 1, "limit 8: скрытая по отключённому триггеру, счётчик")
    _, data = invoke("get_zabbix_problems", {"limit": 1000})
    check.eq((data["total"], data["shown"]), (5, 5), "limit больше числа проблем")
    check.eq(len(calls_of("problem.get")), 6, "limit больше числа проблем: 6 запросов по уровням, без countOutput")
    check.that(all("countOutput" not in call for call in calls_of("problem.get")), "countOutput не нужен, если всё поместилось")
    failed(*invoke("get_zabbix_problems", {"limit": "abc"}), "limit=abc")
    _, data = invoke("get_zabbix_problems", {"limit": 5000})
    check.eq(data["shown"], 5, "limit ограничен сверху")

    print("\n[5] Фильтры")
    text, data = invoke("get_zabbix_problems", {"host": "K601-FS02"})
    check.eq(sorted(p["severity"] for p in data["problems"]), ["average", "high"], "host по техническому имени")
    check.has(text, "🔎 Проблемы на хосте **K601-FS02 (Файловый сервер)**", "заголовок: видимое имя хоста")
    check.eq(calls_of("problem.get")[0]["hostids"], ["101"], "hostids")
    _, data = invoke("get_zabbix_problems", {"host": "K601-DB01"})
    check.eq(data["total"], 2, "host по видимому имени")
    _, data = invoke("get_zabbix_problems", {"host": "k601-db01"})
    check.eq(data["total"], 2, "host без учёта регистра")
    text, data = invoke("get_zabbix_problems", {"host": "no-such-host"})
    check.has(text, "Хост «no-such-host» не найден", "неизвестный хост")
    failed(text, data, "неизвестный хост")
    _, data = invoke("get_zabbix_problems", {"hostgroup": "Discovered hosts"})
    check.eq(data["by_host"], {"K601-DB01": 2, "Точка доступа K601-AP07": 1}, "hostgroup")
    text, data = invoke("get_zabbix_problems", {"hostgroup": "No group"})
    check.has(text, "Группа хостов «No group» не найдена", "неизвестная группа")
    _, data = invoke("get_zabbix_problems", {"host": "K601-AP07", "hostgroup": "Linux servers"})
    check.eq(data["scope"], {"host": "Точка доступа K601-AP07", "hostgroup": None}, "host приоритетнее hostgroup")
    _, data = invoke("get_zabbix_problems", {"severities": "high,disaster"})
    check.eq([p["severity"] for p in data["problems"]], ["disaster", "high", "high"], "severities: high,disaster")
    check.eq(len(calls_of("problem.get")), 2, "severities: запросы только по нужным уровням")
    _, data = invoke("get_zabbix_problems", {"severities": "4, 5"})
    check.eq(data["total"], 3, "severities цифрами")
    _, data = invoke("get_zabbix_problems", {"severities": "высокая, Катастрофическая"})
    check.eq(data["total"], 3, "severities по-русски")
    _, data = invoke("get_zabbix_problems", {"severities": "['high', 'disaster']"})
    check.eq(data["total"], 3, "severities списком")
    text, data = invoke("get_zabbix_problems", {"severities": "high,critical"})
    check.has(text, "Неизвестные уровни серьёзности: critical", "неизвестный уровень — ошибка, а не тихое игнорирование")
    failed(text, data, "неизвестный уровень серьёзности")
    _, data = invoke("get_zabbix_problems", {"severities": "information"})
    check.eq(data["total"], 0, "нет проблем такого уровня: пусто, а не все")

    print("\n[6] Группировка")
    text, _ = invoke("get_zabbix_problems", {"group_by": "severity"})
    check.has(text, "### 💀 Катастрофическая (1 проблема)", "группировка по серьёзности")
    check.that("### 🖥️" not in text and "Сводка по хостам" not in text, "по серьёзности: без хостов")
    text, _ = invoke("get_zabbix_problems", {"group_by": "none"})
    check.that("###" not in text, "без группировок")
    check.has(text, "1. 💀 **[Катастрофическая]** Zabbix agent is not available (for 3m)\n   • Хост: K601-DB01", "без группировок указан хост")
    text, _ = invoke("get_zabbix_problems", {"group_by": "HOST"})
    check.has(text, "### 🖥️ K601-DB01", "group_by без учёта регистра")
    text, data = invoke("get_zabbix_problems", {"group_by": "vendor"})
    check.has(text, "Неизвестная группировка group_by=«vendor»", "неизвестная группировка")

    print("\n[7] История за период (event.get)")
    text, data = invoke("get_zabbix_problems", {"time_period": "last_24h"})
    check.eq(calls_of("event.get")[0]["value"], 1, "event.get: только события-проблемы")
    check.that(abs(calls_of("event.get")[0]["time_from"] - (h - 86400)) <= 5, "time_from = now − 24 ч")
    check.that(abs(calls_of("event.get")[0]["time_till"] - h) <= 5, "time_till = now")
    # За 24 ч попадают начавшиеся не раньше now−24ч: A5, A1, HR2 (high), A4, R1 (average), A3 (warning);
    # трёхдневная авария A2 остаётся за пределами периода.
    check.eq([p["name"] for p in data["problems"]], [
        "Service down", "Disk space is critically low (used > 90%)",
        "Disk space is critically low (used > 90%)", "High CPU utilization (over 90% for 1m)",
        "Interface ether1(): Link down", "Interface ether1(): Link down",
    ], "порядок за 24 ч")
    check.eq((data["total"], data["active"], data["resolved"]), (6, 4, 2), "за 24 ч: 6 проблем, 4 активные, 2 решённые")
    resolved = data["problems"][2]
    check.eq(resolved["resolved_at"], msk(h - 72000 + 1500), "время решения из события восстановления")
    check.eq(resolved["duration"], "25 мин 0 с", "длительность решённой")
    check.eq(resolved["ack_message"], "Помог перезапуск", "комментарий решённой")
    check.has(text, f"• Статус: ✅ Решена: {msk(h - 72000 + 1500)}", "статус решённой")
    check.has(text, "• Всего проблем: 6", "статистика за период")
    check.has(text, "• Активных: 4", "статистика: активные")
    check.has(text, "• Решённых: 2", "статистика: решённые")
    check.eq(len(calls_of("event.get")), 7, "event.get: 6 уровней серьёзности + 1 запрос событий восстановления")
    _, data = invoke("get_zabbix_problems", {"time_period": "last_7d"})
    check.eq((data["total"], data["resolved"]), (8, 3), "за 7 дней")
    period_from = datetime.strptime(data["period"]["from"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo("Europe/Moscow"))
    check.that(abs(period_from.timestamp() - (h - 7 * 86400)) <= 5, "period.from в JSON: now − 7 дней")
    _, data = invoke("get_zabbix_problems", {"time_period": "last_week"})
    check.eq(data["period"]["type"], "last_7d", "псевдоним last_week приводится к last_7d")
    check.eq(data["total"], 8, "last_week = 7 дней")
    _, data = invoke("get_zabbix_problems", {"time_period": "last_30d"})
    check.eq((data["total"], data["resolved"]), (9, 4), "за 30 дней")
    _, data = invoke("get_zabbix_problems", {"time_period": "last_month"})
    check.eq(data["total"], 9, "last_month = 30 дней")
    text, data = invoke("get_zabbix_problems", {"time_period": "last_30d", "limit": 2})
    check.eq([p["severity"] for p in data["problems"]], ["disaster", "disaster"], "история: самые серьёзные за 30 дней")
    check.eq((data["total"], data["shown"]), (10, 2), "история: total через countOutput (включая скрытые по отключённым)")
    text, data = invoke("get_zabbix_problems", {"time_period": "yesterday"})
    check.has(text, "Неизвестный период time_period=«yesterday»", "неизвестный период")
    text, data = invoke("get_zabbix_problems", {"time_period": "last_24h", "host": "K601-AP07", "severities": "warning"})
    check.eq([p["name"] for p in data["problems"]], ["Interface ether1(): Link down"], "история + host + severities")
    if args.show:
        print("\n" + invoke("get_zabbix_problems", {"time_period": "last_24h"})[0] + "\n")

    print("\n[8] Произвольный период")
    hour = datetime.fromtimestamp(h - 21600, ZoneInfo("Europe/Moscow"))
    for label, start, expected_from in (
        ("YYYY-MM-DD HH:MM:SS", msk(h - 21600), msk(h - 21600)),
        ("ISO T", msk(h - 21600).replace(" ", "T"), msk(h - 21600)),
        ("ДД.ММ.ГГГГ ЧЧ:ММ", hour.strftime("%d.%m.%Y %H:%M"), hour.strftime("%Y-%m-%d %H:%M:00")),
        ("Unix-строка", str(h - 21600), msk(h - 21600)),
    ):
        _, data = invoke("get_zabbix_problems", {"time_period": "custom", "time_from": start, "time_till": h + 3600})
        check.eq((data["period"]["from"], data["period"]["till"]), (expected_from, msk(h + 3600)), f"custom {label}: границы")
        check.eq(data["total"], 5, f"custom {label}: 5 проблем (A1, A3, A4, A5, R1); N1 скрыта по отключённому триггеру")
    _, data = invoke("get_zabbix_problems", {"time_period": "custom", "time_from": "2026-01-01T00:00:00+03:00", "time_till": "2026-12-31"})
    check.eq(data["period"]["till"], "2026-12-31 00:00:00", "custom: явная зона ISO и дата без времени")
    for label, params in (
        ("нет time_till", {"time_period": "custom", "time_from": msk(h - 3600)}),
        ("нет обоих", {"time_period": "custom"}),
        ("мусор", {"time_period": "custom", "time_from": "вчера", "time_till": msk(h)}),
        ("from позже till", {"time_period": "custom", "time_from": msk(h), "time_till": msk(h - 3600)}),
        ("бесконечность", {"time_period": "custom", "time_from": float("inf"), "time_till": h}),
    ):
        text, data = invoke("get_zabbix_problems", params)
        failed(text, data, f"custom: {label}")
    text, _ = invoke("get_zabbix_problems", {"limit": "inf"})
    check.has(text, "Параметр limit должен быть целым числом", "limit=inf — понятная ошибка ввода")
    check.eq(calls_of("event.get"), [], "custom с ошибкой: к Zabbix не обращаемся")
    text, data = invoke("get_zabbix_problems", {"time_period": "last_7d", "time_from": msk(h - 60)})
    check.eq(data["total"], 8, "time_from при готовом периоде игнорируется (как в исходнике)")

    print("\n[9] Часовой пояс")
    _, offset = invoke("get_zabbix_problems", {"host": "K601-DB01", "severities": "high"}, {**creds, "timezone": "+03:00"})
    _, zone = invoke("get_zabbix_problems", {"host": "K601-DB01", "severities": "high"}, creds)
    check.eq(offset["problems"][0]["started_at"], zone["problems"][0]["started_at"], "+03:00 даёт то же время, что Europe/Moscow")
    check.eq(offset["timezone"], "+03:00", "timezone в JSON: смещение")
    _, utc = invoke("get_zabbix_problems", {"host": "K601-DB01", "severities": "high"}, {**creds, "timezone": "UTC"})
    check.eq(utc["problems"][0]["started_at"], msk(h - 600 - 10800), "UTC: на 3 часа раньше")
    text, data = invoke("get_zabbix_problems", {}, {**creds, "timezone": "Mars/Olympus"})
    check.has(text, "Неизвестный часовой пояс «Mars/Olympus»", "неизвестный часовой пояс")
    failed(text, data, "неизвестный часовой пояс")
    _, data = invoke("get_zabbix_problems", {}, {**creds, "timezone": ""})
    check.eq(data["timezone"], "Europe/Moscow", "пустой часовой пояс: Europe/Moscow по умолчанию")

    print("\n[10] Отправка события")
    text, data = invoke("send_zabbix_event", {"host": "K601-FS02", "key": "dify.event", "value": "Инцидент #42 зафиксирован"})
    check.has(text, "✅ Событие отправлено в Zabbix: хост «K601-FS02», ключ «dify.event», время", "успешная отправка")
    check.has(text, "Zabbix принял значение (itemid 5001)", "itemid в ответе")
    check.eq(data["success"], True, "JSON success")
    check.eq(data["itemid"], "5001", "JSON itemid")
    check.eq(fake.pushed[0]["value"], "Инцидент #42 зафиксирован", "значение передано как есть")
    check.that(abs(int(fake.pushed[0]["clock"]) - time.time()) < 5, "clock = текущее время")
    check.eq(data["time"], msk(data["clock"]), "время в JSON")
    _, data = invoke("send_zabbix_event", {"host": "K601-FS02", "key": "dify.event", "value": {"id": 42, "ok": True}})
    check.eq(json.loads(fake.pushed[-1]["value"]), {"id": 42, "ok": True}, "словарь уходит JSON-строкой")
    text, data = invoke("send_zabbix_event", {"host": "K601-DB01", "key": "no-such-key", "value": "x"})
    check.has(text, "❌ Событие не отправлено в Zabbix: Zabbix не принял значение: No permissions to referred object or it does not exist.", "отказ Zabbix не выдают за успех")
    check.has(text, "с ключом «no-such-key»", "подсказка с ключом")
    failed(text, data, "отказ: нет элемента")
    text, _ = invoke("send_zabbix_event", {"host": "K601-FS02", "key": "disabled.item", "value": "x"})
    check.has(text, "Zabbix не принял значение: Item is disabled.", "отключённый элемент")
    for label, reply, ok in (
        ("response=failure", {"response": "failure", "data": "failed"}, False),
        ("старый формат: успех", {"response": "success", "data": {"itemids": ["777"]}}, True),
        ("старый формат: текст ошибки", {"response": "success", "data": "No permissions to referred object or it does not exist."}, False),
        ("без подтверждения", {"response": "success", "data": []}, False),
    ):
        fake.override["history.push"] = reply
        text, data = invoke("send_zabbix_event", {"host": "K601-FS02", "key": "dify.event", "value": "x"})
        check.eq(data.get("success"), ok, f"history.push {label}: success={ok}")
        if not ok:
            check.has(text, "Zabbix не ", f"history.push {label}: текст отказа")
    del fake.override["history.push"]
    for label, params in (
        ("нет host", {"key": "k", "value": "v"}),
        ("нет key", {"host": "h", "value": "v"}),
        ("пустой value", {"host": "h", "key": "k", "value": "   "}),
        ("value=None", {"host": "h", "key": "k"}),
    ):
        failed(*invoke("send_zabbix_event", params), f"send: {label}")

    print("\n[11] Учётные данные при авторизации")
    check.eq(validate(creds), "", "валидные учётные данные")
    auth = calls_of("user.checkAuthentication")[0]
    check.eq(sorted(auth), ["token"], "checkAuthentication: токен в параметрах")
    check.eq(calls_of("host.get")[-1].get("countOutput"), True, "проверка доступа к хостам")
    check.has(validate({**creds, "zabbix_api_token": "bad"}), "Zabbix не принял API-токен", "неверный токен")
    check.has(validate({**creds, "zabbix_url": ""}), "Не задан адрес Zabbix API", "пустой адрес")
    check.has(validate({**creds, "zabbix_api_token": ""}), "Не задан API-токен", "пустой токен")
    check.has(validate({**creds, "timezone": "Nowhere/Land"}), "Неизвестный часовой пояс", "неверный часовой пояс")
    fake.visible_hosts = False
    check.has(validate(creds), "не видит ни одного хоста", "нет прав на хосты — ошибка авторизации")
    text, data = invoke("get_zabbix_problems", {})
    check.has(text, "нет доступа ни к одному хосту", "нет прав на хосты: не «проблем нет»")
    failed(text, data, "нет прав на хосты")
    fake.visible_hosts = True
    text, data = invoke("get_zabbix_problems", {"severities": "disaster", "host": "K601-FS02"})
    check.eq(data["success"], True, "пустой результат по фильтру (на хосте нет аварий) — не ошибка прав")
    check.eq(data["total"], 0, "пустой результат по фильтру: total=0")
    check.has(text, "✅ на хосте «K601-FS02 (Файловый сервер)» (активные) нет проблем.", "пустой результат: текст")

    print("\n[12] Ошибки связи и API")
    broken = FakeZabbix()
    broken_server = serve(broken)
    broken_creds = {**GOOD, "zabbix_url": f"http://127.0.0.1:{broken_server.server_address[1]}/zabbix/api_jsonrpc.php"}
    broken.token = "other"
    text, data = invoke("get_zabbix_problems", {}, broken_creds)
    check.has(text, "Zabbix не принял API-токен", "ошибка Not authorised от API")
    failed(text, data, "Not authorised")
    broken.auth_error_mode = "http401"
    text, data = invoke("get_zabbix_problems", {}, broken_creds)
    check.has(text, "Zabbix отклонил доступ (HTTP 401)", "HTTP 401 на problem.get")
    failed(text, data, "HTTP 401")
    broken.auth_error_mode, broken.token = "rpc", "good-token"
    broken.override["problem.get"] = RpcError(-32602, "Invalid params.", 'Invalid parameter "/output".')
    text, _ = invoke("get_zabbix_problems", {}, broken_creds)
    check.has(text, "Zabbix API отклонил запрос problem.get: Invalid params: Invalid parameter \"/output\"", "JSON-RPC ошибка: метод и текст")
    broken.override["problem.get"] = {"unexpected": True}
    text, data = invoke("get_zabbix_problems", {}, broken_creds)
    failed(text, data, "неожиданный тип ответа")

    notfound = serve(FakeZabbix(), mode="404")
    text, data = invoke("get_zabbix_problems", {}, {**GOOD, "zabbix_url": f"http://127.0.0.1:{notfound.server_address[1]}/zabbix"})
    check.has(text, "Zabbix API не найден по указанному адресу (HTTP 404)", "HTTP 404: адрес как в исходном инструменте")
    failed(text, data, "HTTP 404")
    page = serve(FakeZabbix(), mode="html")
    text, _ = invoke("get_zabbix_problems", {}, {**GOOD, "zabbix_url": f"http://127.0.0.1:{page.server_address[1]}"})
    check.has(text, "вернул не JSON", "HTML вместо API")
    text, _ = invoke("get_zabbix_problems", {}, {**GOOD, "zabbix_url": f"http://127.0.0.1:{free_port()}"})
    check.has(text, "Нет связи с Zabbix API (ConnectionError)", "нет связи")

    real_post = requests.post

    def slow_post(*post_args: Any, **post_kwargs: Any) -> Any:
        raise requests.Timeout()

    requests.post = slow_post
    text, _ = invoke("get_zabbix_problems", {})
    check.has(text, "Zabbix API не ответил за 15 с", "таймаут")
    requests.post = real_post

    # Класс берём из регистрации: загрузчик SDK выполняет файл инструмента по своему spec
    # и не кладёт модуль в sys.modules, поэтому обычный import дал бы другую копию класса.
    tool_cls = tools["get_zabbix_problems"][1]
    original_load = tool_cls._load
    tool_cls._load = lambda *load_args, **load_kwargs: (_ for _ in ()).throw(RuntimeError("boom"))
    text, data = invoke("get_zabbix_problems", {})
    check.has(text, "внутренняя ошибка инструмента", "непредвиденная ошибка не роняет инструмент")
    check.lacks(text, "boom", "сырой traceback не уходит в ответ")
    failed(text, data, "непредвиденная ошибка")
    tool_cls._load = original_load

    print("\n[13] Обновление проблем (event.acknowledge)")
    # Данные как в примерах пользователя: группа «СПС» с вложенной «СПС/Фиолент» и хост SSE-GW01.
    fake.groups.append({"groupid": "5", "name": "СПС"})
    fake.groups.append({"groupid": "6", "name": "СПС/Фиолент"})
    fake.hosts.append({"hostid": "110", "host": "SSE-GW01", "name": "SSE-GW01 (шлюз)", "groups": ["5", "6"], "items": {}})
    fake.triggers["210"] = {"triggerid": "210", "description": "Interface ether1(): Link down", "hosts": ["110"]}
    fake.triggers["211"] = {"triggerid": "211", "description": "SNAT pool is almost exhausted", "hosts": ["110"]}

    def add_active(eid: int, trigger: str, name: str, severity: int, clock: int) -> dict[str, Any]:
        event = {"eventid": str(eid), "source": 0, "object": 0, "objectid": trigger, "value": 1, "name": name,
                 "severity": str(severity), "clock": str(clock), "ns": "0", "acknowledged": "0", "suppressed": "0",
                 "opdata": "", "acknowledges": [], "r_clock": "0", "r_eventid": "0"}
        fake.events.append(event)
        return event

    ev_link = add_active(1101, "210", "Interface ether1(): Link down", 4, h - 600)
    ev_snat = add_active(1102, "211", "SNAT pool is almost exhausted (used > 90%)", 3, h - 300)

    # Пример 2: только «Link down» хоста → information.
    text, data = invoke("update_zabbix_problems", {"host": "SSE-GW01", "problem_contains": "Link down", "new_severity": "information"})
    acks = calls_of("event.acknowledge")
    check.eq(len(acks), 1, "severity: один вызов event.acknowledge")
    check.eq(sorted(acks[0]["eventids"]), ["1101"], "severity: только Link down (не SNAT)")
    check.eq(acks[0]["action"], 12, "severity: маска 8|4 (смена + сообщение)")
    check.eq(acks[0]["severity"], 1, "severity: information = 1")
    check.eq(ev_link["severity"], "1", "MOCK: серьёзность применена")
    check.eq(ev_snat["severity"], "3", "MOCK: SNAT не тронут")
    check.eq((data["success"], data["matched"], data["updated"]), (True, 1, ["1101"]), "severity: JSON")
    check.has(text, "🔧 Обновлено проблем на хосте(ах) «SSE-GW01»: 1 проблема", "severity: заголовок отчёта")
    check.has(text, "→ Информация", "severity: действие в отчёте")

    # Пример 3: suppress всех проблем группы «СПС» (частичное имя + вложенная) на два часа.
    text, data = invoke("update_zabbix_problems", {"hostgroup": "спс", "suppress_for": "2h"})
    acks = calls_of("event.acknowledge")
    check.eq(sorted(acks[0]["eventids"]), ["1101", "1102"], "suppress: обе проблемы СПС (включая вложенную группу)")
    check.eq(acks[0]["action"], 36, "suppress: маска 32|4")
    check.that(abs(int(acks[0]["suppress_until"]) - (time.time() + 7200)) <= 15, "suppress: до now+2ч")
    check.eq((ev_link["suppressed"], ev_snat["suppressed"]), ("1", "1"), "MOCK: подавлены")
    check.eq((data["matched"], sorted(data["updated"])), (2, ["1101", "1102"]), "suppress: JSON")
    check.has(text, "скрыты (suppress) на 2 ч 0 мин", "suppress: действие в отчёте")

    # Пример 1: подтвердить и закрыть все события хоста с комментарием.
    text, data = invoke("update_zabbix_problems", {"host": "SSE-GW01", "acknowledge": True, "close": True, "message": "Переключение рабочих мест"})
    acks = calls_of("event.acknowledge")
    check.eq(acks[0]["action"], 7, "ack+close: маска 1|2|4")
    check.eq(acks[0]["message"], "Переключение рабочих мест", "ack+close: комментарий передан")
    check.eq((ev_link["acknowledged"], ev_snat["acknowledged"]), ("1", "1"), "MOCK: подтверждены")
    check.that(ev_link["r_clock"] != "0" and ev_snat["r_clock"] != "0", "MOCK: закрыты (r_clock)")
    check.eq(data["matched"], 2, "ack+close: JSON")
    check.has(text, "закрыты", "ack+close: действие в отчёте")

    # Ошибки — до обращения к event.acknowledge.
    text, data = invoke("update_zabbix_problems", {"host": "K601-FS02"})
    check.has(text, "Не указано ни одного действия", "без действия — ошибка")
    failed(text, data, "без действия")
    check.eq(calls_of("event.acknowledge"), [], "без действия: записи нет")
    text, data = invoke("update_zabbix_problems", {"host": "K601-FS02", "close": True, "suppress_for": "1h"})
    check.has(text, "close и suppress_for исключают друг друга", "close+suppress — ошибка")
    failed(text, data, "close+suppress")
    text, data = invoke("update_zabbix_problems", {"host": "no-such-host", "acknowledge": True})
    check.has(text, "не найдены в Zabbix", "несуществующий хост")
    failed(text, data, "хост не найден")
    text, data = invoke("update_zabbix_problems", {"hostgroup": "нет-такой-группы", "acknowledge": True})
    check.has(text, "Групп хостов с «нет-такой-группы»", "несуществующая группа")
    check.eq(calls_of("event.acknowledge"), [], "ошибки фильтров: ни одной записи")

    # limit: под условие больше, чем разрешено — отказ без записей.
    text, data = invoke("update_zabbix_problems", {"host": "K601-FS02", "close": True, "limit": 1})
    check.has(text, "это больше limit=1. Ничего не изменено", "limit превышен: отказ")
    failed(text, data, "limit превышен")
    check.eq(calls_of("event.acknowledge"), [], "limit превышен: записей нет")
    check.that(all(ev["r_clock"] == "0" for ev in fake.events if ev["eventid"] in ("1001", "1004")), "limit превышен: проблемы не закрыты")

    # Нет подходящих активных проблем — успех, но пусто.
    text, data = invoke("update_zabbix_problems", {"host": "SSE-GW01", "acknowledge": True})
    check.has(text, "не найдено — ничего не изменено", "все уже закрыты: пустой результат")
    check.eq((data["success"], data["matched"]), (True, 0), "пустой результат: JSON")

    # Хосты берутся из trigger.get (problem.get не принимает selectHosts — как на реальном сервере);
    # проблема отключённого триггера (1011) не обновляется и раскрыта в отчёте.
    text, data = invoke("update_zabbix_problems", {"host": "K601-DB01", "severities": "disaster", "acknowledge": True})
    acks = calls_of("event.acknowledge")
    check.eq(len(acks), 1, "host по триггерам: один вызов event.acknowledge")
    check.eq(acks[0]["eventids"], ["1002"], "host по триггерам: только активная disaster, без 1011 (disabled trigger)")
    check.that(all("selectHosts" not in call for call in calls_of("problem.get")), "problem.get без selectHosts (реальный сервер его отклоняет)")
    check.eq(data["skipped_disabled"], 1, "счётчик пропущенных по отключённым триггерам")
    check.has(text, "🚫 Пропущено по отключённым триггерам/хостам: 1", "пропущенные видны в отчёте")
    check.eq(fake.events[[e["eventid"] for e in fake.events].index("1011")]["acknowledged"], "0", "1011 не тронута")

    # Отказ Zabbix при применении — честно сообщается, success=false.
    fake.override["event.acknowledge"] = RpcError(-32602, "Invalid params.", "No permissions to referred object or it does not exist!")
    text, data = invoke("update_zabbix_problems", {"host": "K601-DB01", "acknowledge": True})
    check.has(text, "⚠️ Ошибки применения", "отказ API отражён в отчёте")
    check.eq(data["success"], False, "отказ API: success=false")
    check.eq(data["updated"], [], "отказ API: updated пуст")
    del fake.override["event.acknowledge"]

    print("\n[14] Адрес API")
    cases = {
        "http://host": "http://host/api_jsonrpc.php",
        "https://host/": "https://host/api_jsonrpc.php",
        "http://host/zabbix": "http://host/zabbix/api_jsonrpc.php",
        "http://host/zabbix/": "http://host/zabbix/api_jsonrpc.php",
        "http://host/zabbix/api_jsonrpc.php": "http://host/zabbix/api_jsonrpc.php",
        "host:8080/zabbix": "http://host:8080/zabbix/api_jsonrpc.php",
    }
    for given, expected in cases.items():
        check.eq(api_module.normalize_api_url(given), expected, f"normalize_api_url({given!r})")

    # ---- 15. Реальный сервер (только чтение) ---------------------------------------------
    if args.real:
        print("\n[15] Реальный Zabbix (read-only)")
        source = open(args.real[1], encoding="utf-8").read()
        token = re.search(r'self\.zabbix_token\s*=\s*\(\s*"([0-9a-f]+)"', source).group(1)
        real_creds = {"zabbix_url": args.real[0], "zabbix_api_token": token, "timezone": "Europe/Moscow"}
        counted = {"n": 0}

        def counting_post(*post_args: Any, **post_kwargs: Any) -> Any:
            counted["n"] += 1
            return real_post(*post_args, **post_kwargs)

        requests.post = counting_post
        print("  проверка учётных данных:", validate(real_creds) or "OK")
        for label, params in (
            ("активные high/disaster, limit=5", {"severities": "high,disaster", "limit": 5}),
            ("за 24 ч, limit=3", {"time_period": "last_24h", "limit": 3}),
        ):
            started, counted["n"] = time.time(), 0
            text, data = invoke("get_zabbix_problems", params, real_creds)
            print(f"\n  --- {label}: {len(text)} симв., {counted['n']} запрос(ов) к Zabbix, {time.time() - started:.2f} с")
            print("\n".join("  " + line for line in text.splitlines()[:60]))
            print(f"  JSON: total={data['total']} shown={data['shown']} active={data['active']} resolved={data['resolved']}")
        requests.post = real_post

    print(f"\nИтог: проверок {check.passed + len(check.failures)}, прошло {check.passed}, упало {len(check.failures)}")
    return 1 if check.failures else 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    # SDK патчит сокеты и потоки через gevent — корректно остановить мок-серверы в конце
    # нельзя, поэтому выходим сразу, не дожидаясь фоновых greenlet.
    os._exit(code)
