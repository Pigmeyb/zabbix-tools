# Zabbix Tools для Dify

Плагин-инструмент (tool plugin): отправка событий в Zabbix и разбор проблем.
Порт инструмента «Zabbix Event Sender & Problem Analyzer» из OpenWebUI.

| Инструмент | Что делает |
| --- | --- |
| `send_zabbix_event` | Отправляет значение в элемент данных типа «Zabbix trapper» (`history.push`) и подтверждает, что Zabbix его принял. |
| `get_zabbix_problems` | Активные проблемы либо все проблемы, начавшиеся за период (включая решённые), со сводкой по серьёзности и хостам. |

Оба инструмента возвращают `text` (отчёт для модели и пользователя) и `json` (те же данные
для переменных узла «Инструмент» в Workflow и Chatflow).

## Установка

1. Упаковать папку плагина: `dify plugin package ./zabbix_tools` — получится `zabbix_tools.difypkg`.
   CLI скачивается со страницы релизов [dify-plugin-daemon](https://github.com/langgenius/dify-plugin-daemon/releases).
2. В Dify: **Plugins → Install Plugin → Via Local File** (или перетащить файл на страницу плагинов).
3. Self-hosted Dify по умолчанию отклоняет неподписанные пакеты. Для внутренней среды задайте
   `FORCE_VERIFYING_SIGNATURE=false` в `docker/.env` и перезапустите Dify
   (`docker compose down && docker compose up -d`). Более строгий вариант — подписать пакет своим ключом:
   [Third-Party Signature Verification](https://docs.dify.ai/en/develop-plugin/publishing/standards/third-party-signature-verification).
4. Авторизовать плагин: **Tools → Zabbix Tools → Authorize**:

| Поле | Значение |
| --- | --- |
| Zabbix API URL | `http://<zabbix-host>/api_jsonrpc.php` (путь `/api_jsonrpc.php` добавится сам, если указать только адрес фронтенда) |
| API token | Токен пользователя Zabbix |
| Time zone | `Europe/Moscow` (по умолчанию) |

При сохранении плагин проверяет токен, часовой пояс и то, что пользователь видит хотя бы один хост.

## Использование

- **Agent**: добавьте инструменты в агента — модель вызывает их сама, описания для неё на русском.
- **Workflow / Chatflow**: узел «Tool» → выберите инструмент, параметры задайте переменными.
  Выходы узла: `text`, `json` (`total`, `active`, `resolved`, `by_severity`, `by_host`, `problems`).

Примеры вопросов агенту: «Какие аварии сейчас открыты?», «Что случилось за последние сутки на K601-FS02?»,
«Зафиксируй инцидент в Zabbix».

## Требования к окружению

- Плагин выполняется в контейнере `plugin_daemon`: ему нужен сетевой доступ к адресу Zabbix.
- Если для демона заданы `HTTP_PROXY` / `HTTPS_PROXY`, добавьте хост Zabbix в `NO_PROXY`.
- Для работы нужны только права на чтение хостов. Не используйте токен Super admin: инструмент
  `send_zabbix_event` позволяет модели записывать значения в Zabbix.

## Отличия от версии для OpenWebUI

- Адрес, токен и часовой пояс хранятся в учётных данных Dify, а не в коде.
- Время в отчётах — в часовом поясе Zabbix, а не в поясе процесса (в контейнере это UTC).
- Режимы истории (`last_24h`, `last_7d`, `last_30d`, `custom`) возвращают и решённые проблемы
  через `event.get`; `problem.get` отдаёт только открытые.
- В «активные» не попадают недавно решённые проблемы (флаг `recent` больше не используется).
- При лимите отбираются самые серьёзные проблемы, а не последние; в отчёте указано общее число.
- `send_zabbix_event` различает отказ Zabbix: `history.push` отвечает `success` даже на отклонённое значение.
- Ошибки фильтров не игнорируются молча, сортировка при равной серьёзности — по времени.
