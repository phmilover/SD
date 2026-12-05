# ВышМаркет — заказы и оплата

> «Зато это последнее ДЗ на курсе». КПО, домашнее задание №4: асинхронное межсервисное взаимодействие.

Серверная часть маркетплейса: пользователь заводит счёт, пополняет его и оформляет заказ. Оплата уходит асинхронно через брокер сообщений. Брокер может доставить событие дважды, но деньги за заказ списываются один раз. Параллельные операции над балансом не теряют обновления.

**Стек:** Python 3.12 · [FastAPI](https://fastapi.tiangolo.com/) (REST и Swagger) · RabbitMQ (`pika`) · SQLite (своя база у каждого сервиса) · `httpx` (gateway) · Docker Compose · `pytest` + `pytest-cov` · `ruff`.

**Итог проверки:** 101 тест, покрытие **100%** (строки и ветви, без `main.py`), `ruff check` без замечаний. `docker compose up` поднимает RabbitMQ и три сервиса. На живых контейнерах проверены оплата, нехватка денег, дубли сообщений, битое сообщение в dead-letter очередь, остановка Payments и остановка RabbitMQ. Postman-коллекция проходит целиком (`newman`: 20 запросов, 34 проверки, 0 ошибок).

---

## Содержание

1. [Запуск](#1-запуск)
2. [Что умеет: требования → код](#2-что-умеет-требования--код)
3. [Архитектура](#3-архитектура)
4. [API](#4-api)
5. [Сценарий создания заказа](#5-сценарий-создания-заказа)
6. [Паттерны отказоустойчивости](#6-паттерны-отказоустойчивости)
7. [Обработка сбоев](#7-обработка-сбоев)
8. [Тесты](#8-тесты)
9. [Чего сознательно нет](#9-чего-сознательно-нет)
10. [Роль ИИ](#10-роль-ии)

---

## 1. Запуск

```bash
cd SD4
docker compose up --build
```

| Адрес | Что там |
|---|---|
| http://localhost:8000/docs | **Swagger API Gateway**: единственная точка входа для клиентов |
| http://localhost:15672 | веб-интерфейс RabbitMQ (`guest` / `guest`): очереди, сообщения, dead-letter |

Наружу открыт gateway и интерфейс RabbitMQ (чтобы показать очереди). Orders и Payments снаружи недоступны: клиент не может обойти gateway. Чтобы показать Swagger внутренних сервисов (http://localhost:8001/docs и http://localhost:8002/docs):

```bash
docker compose -f docker-compose.yml -f docker-compose.debug.yml up --build
```

**Postman.** Импортируйте [`postman/VyshMarket.postman_collection.json`](postman/VyshMarket.postman_collection.json) и запустите **всю коллекцию одним прогоном** (Run collection). Если запускаете папки по отдельности, включите «Keep variable values»: иначе папки 2–4 потеряют пользователя из папки 1. Из консоли: `newman run postman/VyshMarket.postman_collection.json`. Первый запрос выбирает нового пользователя `pm-<время>`, поэтому коллекцию можно запускать повторно. Запросы «статус заказа» сами повторяются, пока заказ в `NEW`, потому что оплата асинхронная. У каждого запроса есть тесты.

**Быстрая проверка из консоли** (`X-User-Id` — это «user_id из готовой инфраструктуры»):

```bash
H='X-User-Id: alice'
curl -X POST localhost:8000/accounts -H "$H"
curl -X POST localhost:8000/accounts/deposit -H "$H" -H 'Content-Type: application/json' -d '{"amount": "500.00"}'
curl -X POST localhost:8000/orders -H "$H" -H 'Content-Type: application/json' \
     -d '{"amount": "199.90", "description": "Кружка с гербом"}'      # ответ: status NEW
curl localhost:8000/orders -H "$H"                                   # через секунду: FINISHED
curl localhost:8000/accounts/balance -H "$H"                          # 300.10
```

**Посмотреть сбои:**

```bash
docker compose stop payments      # заказы принимаются и ждут в NEW
docker compose start payments     # оплата догоняется, статусы обновляются
docker compose stop rabbitmq      # заказы принимаются, события копятся в outbox
docker compose start rabbitmq     # outbox уходит в брокер
curl localhost:8000/health        # состояние gateway и обоих сервисов
```

**Тесты и стиль без Docker:**

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest --cov
ruff check . && ruff format --check .
```

## 2. Что умеет: требования → код

| # | Требование ТЗ | Где в коде |
|---|---|---|
| 1 | Создание счёта, пополнение, баланс | [`payments_service/app.py`](payments/payments_service/app.py), [`PaymentRepository`](payments/payments_service/repository.py) |
| 2 | Создание заказа, список заказов, статус заказа | [`orders_service/app.py`](orders/orders_service/app.py), [`OrderRepository`](orders/orders_service/repository.py) |
| 3 | Создание заказа асинхронно запускает оплату | заказ `NEW` + событие в outbox одной транзакцией → [`OutboxRelay`](orders/orders_service/outbox.py) → RabbitMQ |
| 4 | Transactional Outbox в Orders | таблица `outbox` в [`repository.py`](orders/orders_service/repository.py), relay в [`outbox.py`](orders/orders_service/outbox.py) |
| 5 | Transactional Inbox и Outbox в Payments | [`receive`, `process_next`](payments/payments_service/repository.py) и [`outbox.py`](payments/payments_service/outbox.py) |
| 6 | Списание ровно один раз (effectively exactly once) | дедупликация по `message_id` в inbox + `PRIMARY KEY order_id` в `payments`, раздел [6](#6-паттерны-отказоустойчивости) |
| 7 | Параллельные операции над балансом | атомарные `UPDATE … SET balance = balance ± x`, раздел [6](#6-паттерны-отказоустойчивости) |
| 8 | Результат оплаты меняет статус заказа | [`PaymentResultHandler`](orders/orders_service/results.py): `FINISHED` или `CANCELLED` |
| 9 | API Gateway только маршрутизирует | [`gateway/app.py`](gateway/gateway/app.py): без состояния и бизнес-логики |
| 10 | Postman и Swagger | [коллекция](postman/VyshMarket.postman_collection.json), `/docs` у каждого сервиса |
| 11 | Dockerfile и `docker compose up` | [`docker-compose.yml`](docker-compose.yml), `Dockerfile` в каждой папке сервиса |

## 3. Архитектура

```mermaid
flowchart LR
    Client(["Пользователь<br/>Postman, Swagger"]) -->|"HTTP :8000<br/>X-User-Id"| GW
    subgraph compose ["docker compose"]
        GW["API Gateway<br/>только маршрутизация"]
        OR["Orders Service<br/>заказы"]
        PA["Payments Service<br/>счета и оплата"]
        MQ{{"RabbitMQ<br/>exchange vyshmarket"}}
        GW --> OR
        GW --> PA
        OR -- "payment.requested<br/>(outbox)" --> MQ
        MQ -- "payments.requests<br/>(inbox)" --> PA
        PA -- "payment.result<br/>(outbox)" --> MQ
        MQ -- "orders.payment-results" --> OR
        OR --- ORDB[("orders.db<br/>orders · outbox")]
        PA --- PADB[("payments.db<br/>accounts · inbox<br/>payments · outbox")]
    end
```

Архитектурный комитет предложил три сервиса. Нарезка совпадает с предложением: добавлять сервисы нет причин.

| Сервис | Отвечает за | Хранит | Не знает о |
|---|---|---|---|
| **API Gateway** | маршрутизация запросов, перевод сбоев сервисов в понятные ответы | ничего | базах, брокере, правилах оплаты |
| **Orders Service** | создание заказа, список, статус; отправка запроса оплаты; применение результата | `orders`, `outbox` | счетах и балансе |
| **Payments Service** | счета, пополнение, баланс; приём запроса оплаты, списание, отправка результата | `accounts`, `inbox`, `payments`, `outbox` | заказах (видит только `order_id`, `user_id`, сумму) |

Общей базы нет: у каждого сервиса своя SQLite и свой том. Общего кода тоже нет: каждый сервис собирается в свой образ из своей папки, контракт сообщений описан в `messages.py` каждого сервиса. Дублирование небольшое, зато сервисы можно менять независимо.

### Структура

```
SD4/
├── orders/                 Orders Service (:8001)
│   ├── orders_service/     app.py (API, composition root) · repository.py (заказы + outbox)
│   │                       outbox.py (relay) · results.py (результат оплаты)
│   │                       messages.py (контракт) · rabbit.py (RabbitMQ) · db.py · settings.py
│   ├── Dockerfile · requirements.txt
├── payments/               Payments Service (:8002)
│   ├── payments_service/   app.py · repository.py (счета, inbox, платежи, outbox)
│   │                       inbox.py (приём) · outbox.py (relay) · messages.py · rabbit.py · db.py
│   ├── Dockerfile · requirements.txt
├── gateway/                API Gateway (:8000)
│   ├── gateway/            app.py (маршруты) · upstream.py (пересылка и сбои) · settings.py
│   ├── Dockerfile · requirements.txt
├── docker-compose.yml        RabbitMQ + три сервиса
├── docker-compose.debug.yml  открыть :8001 и :8002 для демонстрации Swagger
├── postman/                Postman-коллекция
└── tests/                  тесты сервисов и сквозных сценариев
```

`create_app(settings, publisher, consume)` — единственное место, где собираются зависимости (composition root). Брокер передаётся параметром: тесты подставляют очереди в памяти, код сервиса не меняется (раздел [8](#8-тесты)).

## 4. API

Каждый запрос несёт заголовок `X-User-Id`. Gateway пересылает его сервисам как есть.

| Метод и путь | Сервис | Что делает | Ответы |
|---|---|---|---|
| `POST /accounts` | Payments | создать счёт | 201 · 409 счёт уже есть |
| `POST /accounts/deposit` `{"amount": "500.00"}` | Payments | пополнить счёт | 200 · 404 нет счёта · 422 |
| `GET /accounts/balance` | Payments | баланс | 200 · 404 |
| `POST /orders` `{"amount": "199.90", "description": "…"}` | Orders | создать заказ, **асинхронно** запустить оплату | 201 со статусом `NEW` · 422 |
| `GET /orders` | Orders | заказы пользователя | 200 |
| `GET /orders/{order_id}` | Orders | статус заказа | 200 · 404 (в том числе чужой заказ) |
| `GET /health` | Gateway | состояние gateway и сервисов | 200 |

Заказ: `order_id`, `user_id`, `amount`, `description`, `status`, а также `failure_reason` и `created_at`.

| Статус | Значение |
|---|---|
| `NEW` | заказ создан, оплата идёт |
| `FINISHED` | оплата прошла |
| `CANCELLED` | оплата не удалась: `failure_reason` — `NO_ACCOUNT` (нет счёта) или `NO_FUNDS` (не хватило денег) |

Суммы передаются и возвращаются **строкой** с двумя знаками (`"199.90"`), внутри хранятся целыми копейками: число с плавающей точкой для денег не используется. Ошибки всех сервисов имеют один вид: `{"error", "service", "message"}`.

## 5. Сценарий создания заказа

```mermaid
sequenceDiagram
    actor U as Пользователь
    participant G as API Gateway
    participant O as Orders Service
    participant Q as RabbitMQ
    participant P as Payments Service
    U->>G: POST /orders {amount, description}
    G->>O: POST /orders
    O->>O: BEGIN: заказ NEW + строка в outbox: COMMIT
    O-->>U: 201 {status: NEW}
    Note over O,Q: фоновый relay
    O->>Q: publish payment.requested (message_id), ждёт confirm
    O->>O: пометить событие отправленным
    Q->>P: доставка (at-least-once)
    P->>P: inbox: INSERT message_id (дубль отбрасывается)
    P->>Q: ack
    Note over P: фоновый обработчик inbox
    P->>P: BEGIN: списание + платёж + outbox + inbox обработан: COMMIT
    P->>Q: relay: publish payment.result
    Q->>O: доставка (at-least-once)
    O->>O: UPDATE … WHERE status = 'NEW' → FINISHED или CANCELLED
    O->>Q: ack
    U->>G: GET /orders/{id}
    G->>O: GET /orders/{id}
    O-->>U: 200 {status: FINISHED}
```

По шагам из ТЗ:

1. **Orders** в одной транзакции создаёт заказ `NEW` и записывает задачу на оплату в `outbox` (Transactional Outbox, часть 1). Пользователь сразу получает ответ.
2. **Relay** Orders забирает неотправленные события из `outbox` и публикует их в RabbitMQ с подтверждением брокера (publisher confirm). Только после подтверждения событие помечается отправленным.
3. **Payments** принимает сообщение и сохраняет его в `inbox` (Transactional Inbox, часть 1). Дубль по `message_id` отбрасывается, ack отправляется после коммита.
4. **Payments** обрабатывает `inbox` (Transactional Inbox, часть 2): нет счёта — результат «неуспех», не хватает денег — «неуспех», иначе списывает. Результат записывается в `outbox` Payments (Transactional Outbox) в той же транзакции, что и списание.
5. **Relay** Payments публикует результат. **Orders** получает его и переводит заказ в `FINISHED` или `CANCELLED`. Inbox здесь не нужен: применение результата идемпотентно, это разрешено ТЗ.

## 6. Паттерны отказоустойчивости

### Гарантии доставки

Брокер даёт **at-least-once**: сообщение не теряется, но может прийти повторно. Все гарантии построены так, чтобы повтор был безвреден.

| Где может случиться сбой | Что происходит | Чем закрыто |
|---|---|---|
| Orders упал после создания заказа, до отправки | событие осталось в `outbox` | relay отправит после перезапуска |
| Orders отправил, но упал до пометки «отправлено» | событие уйдёт повторно с тем же `message_id` | inbox Payments отбросит дубль |
| RabbitMQ недоступен | `publish` бросает ошибку, событие остаётся в `outbox` | relay повторяет каждые 0,2 с; заказы принимаются |
| Payments упал после приёма, до обработки | сообщение лежит в `inbox` без отметки «обработано» | обработка продолжится после перезапуска |
| Payments упал посреди обработки | транзакция откатилась целиком: ни списания, ни события | сообщение пройдёт заново с нуля |
| Payments обработал, но результат не ушёл | результат лежит в `outbox` | relay отправит позже |
| Результат пришёл в Orders дважды | второй раз ничего не меняет | `UPDATE … WHERE status = 'NEW'` |
| Сообщение битое | не обрабатывается ни при каком повторе | проверка контракта до inbox: сообщение уходит в dead-letter `*.dlq` и не блокирует очередь |

### Списание ровно один раз (effectively exactly once)

Доставка «ровно один раз» невозможна, поэтому получаем тот же эффект идемпотентной обработкой. Дубли отсекаются в двух местах:

1. **`inbox.message_id UNIQUE`.** Повторная доставка того же сообщения не создаёт новой строки в inbox.
2. **`payments.order_id PRIMARY KEY`.** Даже если то же требование придёт под другим `message_id`, платёж по заказу уже есть, и повторного списания не будет.

Списание, запись платежа, событие в `outbox` и отметка «обработано» выполняются **одной транзакцией**. Нельзя оказаться в состоянии «деньги списаны, а результата нет» или наоборот.

### Параллельные операции над балансом

Баланс меняется только атомарными инструкциями в самой БД, без шаблона «прочитал, посчитал, записал»:

```sql
UPDATE accounts SET balance_cents = balance_cents + :x WHERE user_id = :u;                   -- пополнение
UPDATE accounts SET balance_cents = balance_cents - :x WHERE user_id = :u AND balance_cents >= :x;  -- списание
```

Условие `balance_cents >= :x` — это compare-and-swap: если денег не хватило, `rowcount = 0`, и баланс не уходит в минус. Дополнительно стоит `CHECK (balance_cents >= 0)`. Транзакции открываются как `BEGIN IMMEDIATE`: параллельные писатели SQLite выстраиваются в очередь и ничего не теряют. Тесты запускают десятки потоков: 200 параллельных пополнений дают ровно сумму, а 20 заказов по 10 ₽ на счёте со 100 ₽ дают ровно 10 успешных.

### Порядок и гонки между заказами

Заказы одного пользователя обрабатываются по порядку попадания в inbox. Если денег хватает не на все, оплачены будут первые по очереди, остальные получат `CANCELLED / NO_FUNDS`.

## 7. Обработка сбоев

| Что упало | Что видит пользователь |
|---|---|
| Orders | gateway отвечает 503 `service_unavailable` и называет сервис; Payments работает |
| Payments (синхронные ручки) | 503 для счетов; заказы по-прежнему принимаются и ждут в `NEW` |
| RabbitMQ | всё синхронное работает; новые заказы остаются `NEW`, пока брокер не вернётся |
| Сервис долго отвечает | 504 `service_timeout` (таймаут 5 с) |
| Сервис ответил 5xx | 502 `service_error` |
| Неверные данные | 422 с описанием поля; 404 на чужой или неизвестный заказ |

После возвращения упавшего сервиса или брокера ничего не нужно делать вручную: outbox, inbox и переподключение к RabbitMQ работают сами.

## 8. Тесты

```bash
pytest --cov      # 101 тест, покрытие строк и ветвей 100% (без main.py)
```

- **Сквозные** ([`test_flow.py`](tests/test_flow.py)): через gateway, оба сервиса и брокер в памяти. Успешная оплата, нехватка денег, нет счёта, брокер доставляет всё дважды, пятикратный повтор запроса, падение брокера, изоляция пользователей.
- **Orders**: атомарность «заказ + событие», валидация, чужие заказы, идемпотентность результата, relay и обрыв между publish и отметкой.
- **Payments**: дубли в inbox, один заказ под разными `message_id`, битые сообщения, откат при падении, **параллельные пополнения и списания в потоках**.
- **Gateway**: маршруты, пересылка тела и заголовка, 502/503/504, валидация до обращения к сервису.
- **Адаптер RabbitMQ** ([`test_rabbit.py`](tests/test_rabbit.py)): `pika` подменён, проверяются ack/nack, переподключение и закрытие соединений.

Сервисы обращаются к брокеру через интерфейс `Publisher`, который в тестах заменён очередями в памяти. Настоящий RabbitMQ проверяется вручную через `docker compose up` и Postman (раздел [1](#1-запуск)); `main.py` — точка запуска, юнит-тестами не покрыта.

## 9. Чего сознательно нет

- **Нет склада и остатков**, как просит ТЗ.
- **SQLite вместо PostgreSQL.** Для этой задачи хватает SQLite, а гарантии (транзакции, `UNIQUE`, атомарный `UPDATE`) те же. В боевой системе была бы PostgreSQL; код хранилища изолирован в `repository.py`.
- **Нет идемпотентности создания заказа на стороне клиента** (`Idempotency-Key`): если клиент повторил `POST /orders` после таймаута, будет два заказа. ТЗ требует защиты от дублей сообщений между сервисами, а не повторов клиента.
- **Нет авторизации.** `X-User-Id` приходит от «готовой инфраструктуры», как сказано в ТЗ.
- **Нет возврата денег при отмене и повторной оплаты.** `CANCELLED` — конечный статус.
- **Нет очистки outbox и inbox.** В продакшене старые обработанные записи удаляли бы по расписанию.
- **Один экземпляр каждого сервиса.** Несколько экземпляров Payments потребовали бы `SELECT … FOR UPDATE SKIP LOCKED` и PostgreSQL; сейчас обработку inbox сериализует SQLite.

## 10. Роль ИИ

**Что сделал ИИ** (ассистент Claude):

- работал как ассистент при написании кода по согласованной архитектуре: предлагал реализацию сервисов, outbox/inbox, адаптера RabbitMQ, тестов и Postman-коллекции;
- помогал с проверками: прогон тестов и покрытия, `ruff`, запуск `docker compose up` и сценарии отказа сервисов;
- провёл независимое ревью вторым ИИ (Codex): по его замечаниям битый запрос оплаты проверяется до inbox и уходит в dead-letter очередь (раньше число вне диапазона SQLite блокировало очередь), у RabbitMQ задано имя узла, чтобы очереди переживали пересоздание контейнера, у `pika` заданы таймауты и закрытие соединений при повторах, `X-User-Id` ограничен ASCII, переполнение баланса отклоняется, описан запуск Postman;
- помогал оформить README и диаграммы.

**Что решил и сделал я:**

- выбрал стек (Python, FastAPI, SQLite, Docker Compose) и подход к качеству: тесты поведения, `ruff`, README с обоснованием решений;
- выбрал брокер: RabbitMQ, потому что для at-least-once с ack достаточно простого брокера, а Kafka избыточна для задания;
- согласовал архитектуру до реализации: три сервиса по предложению комитета, свои базы, два уровня защиты от дублей (inbox по `message_id` и платёж по `order_id`), атомарные `UPDATE` вместо блокировок в коде, отсутствие inbox в Orders;
- принял сознательные упрощения из раздела 9;
- проверил работу вручную: Swagger, Postman, остановку сервисов и брокера через `docker compose stop`.
