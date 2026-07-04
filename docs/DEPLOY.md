# Деплой Golub на VPS — пошаговая инструкция

Полный цикл разворачивания relay с нуля, без участия разработчика.
Время: ~30–60 минут.

## 0. Что подготовить заранее

| Что | Где взять |
|---|---|
| VPS (Ubuntu 22.04+, 1 ГБ RAM хватает) | см. «Выбор VPS» ниже |
| Ящик для **бота** | отдельный ящик; НЕ ящик пользователя |
| Ящик **пользователя** на Яндексе | тот, что настроен в Delta Chat на телефоне |
| `api_id` / `api_hash` Telegram | [my.telegram.org/apps](https://my.telegram.org/apps), под своим аккаунтом |
| Телефон с Delta Chat | профиль на ящике пользователя уже настроен |

### Выбор VPS — проверьте SMTP!

Многие хостеры блокируют исходящий SMTP (порты 25/465/587) для борьбы со спамом:

- **DigitalOcean — не подходит**: SMTP заблокирован, разблокировку новым
  аккаунтам не дают.
- **Hetzner — подходит**: блокируются только 25/465 в первый месяц, порт 587
  (STARTTLS) открыт — mailbox.org и Яндекс его поддерживают.
- Проверка с VPS (должен прийти ответ сервера, а не таймаут):

```bash
timeout 10 openssl s_client -connect smtp.yandex.ru:465 -quiet </dev/null | head -3
timeout 10 openssl s_client -connect smtp.mailbox.org:587 -starttls smtp -quiet </dev/null | head -3
```

### Выбор ящика бота

- **Яндекс** (`golub-bot@yandex.ru`): лимит **~300 писем/сутки** по SMTP —
  хватает на личные диалоги, группы держите выключенными
  (`forward_groups = false`, `daily_email_budget = 250`).
  Нужен пароль приложения (id.yandex.ru -> Безопасность) и включённый IMAP.
- **mailbox.org** (~2.5 €/мес): лимит ~10000/сутки (мягкий порог ~5000) —
  можно включить группы (`forward_groups = true`, `daily_email_budget = 4000`).
  Серверы: `imap.mailbox.org:993`, `smtp.mailbox.org:465` (или 587).

## 1. Установка на VPS

```bash
sudo adduser --system --group --home /opt/golub golub
sudo apt update && sudo apt install -y python3-venv python3-pip unzip ffmpeg
# ffmpeg — для голосовых (перекодировка Opus<->AAC); без него голосовые
# приходят файлом, а не проигрываемым сообщением
# скопируйте код проекта в /opt/golub (git clone / rsync / scp)
cd /opt/golub
sudo -u golub python3 -m venv .venv
sudo -u golub .venv/bin/pip install -r requirements.txt
```

### libtdjson (обязательно свежий!)

`library_path` в конфиге нужно заполнять **всегда**: вшитая в `python-telegram`
библиотека и старая (отказ `UPDATE_APP_TO_LOGIN` от Telegram), и собрана
только под Linux/macOS x86_64 — на Mac с Apple Silicon упадёт с ошибкой
`incompatible architecture (have 'x86_64', need 'arm64')`.

Проще всего вытащить свежий бинарь из wheel-пакета `aiotdlib`:

```bash
pip download aiotdlib --no-deps -d /tmp/w
unzip -o /tmp/w/aiotdlib-*.whl -d /tmp/w
mkdir -p /opt/golub/data/lib
# выберите файл под свою платформу:
cp /tmp/w/aiotdlib/tdlib/libtdjson_linux_amd64.so    /opt/golub/data/lib/libtdjson.so      # Linux x86_64
# cp /tmp/w/aiotdlib/tdlib/libtdjson_linux_arm64.so   /opt/golub/data/lib/libtdjson.so     # Linux arm64
# cp /tmp/w/aiotdlib/tdlib/libtdjson_darwin_arm64.dylib  data/lib/libtdjson.dylib          # macOS Apple Silicon
# cp /tmp/w/aiotdlib/tdlib/libtdjson_darwin_amd64.dylib  data/lib/libtdjson.dylib          # macOS Intel
```

Путь укажите в конфиге: `library_path = "/opt/golub/data/lib/libtdjson.so"`
(на macOS — полный путь к `.dylib`).

## 2. Конфигурация

```bash
cp config.example.toml config.toml
chmod 600 config.toml   # там пароли
```

Заполните `config.toml` (все поля описаны в комментариях примера):

- `[telegram]` — `api_id`, `api_hash`, `phone`, произвольный
  `database_encryption_key`, `library_path`;
- `[bot_email]` — адрес и пароль ящика бота (+ `imap_server`/`smtp_server`,
  если не Яндекс; для порта 587 укажите `smtp_port = 587`);
- `[user]` — адрес пользователя; опционально пароль приложения для чистки
  ящика (`keep_days`);
- `[relay]` — бюджет и группы под выбранный ящик бота (см. таблицу выше).

## 3. Первичная инициализация (интерактивно, один раз)

```bash
cd /opt/golub
sudo -u golub .venv/bin/python -m golub init
```

Что произойдёт:

1. Настроится почтовый аккаунт бота (проверка IMAP/SMTP — минута-две).
2. TDLib спросит **код подтверждения** из Telegram (придёт в приложение
   на телефоне), при включённой 2FA — облачный пароль.
3. Сессия сохранится в `data/` — больше код спрашивать не будет.

Если на шаге 2 ошибка `UPDATE_APP_TO_LOGIN` — libtdjson старый, см. раздел 1.

## 4. Связка с телефоном (QR)

```bash
sudo -u golub .venv/bin/python -m golub qr
```

Команда напечатает QR прямо в терминал, сохранит `data/invite-qr.png`
и покажет ссылку-приглашение (её можно просто открыть на телефоне,
если сканировать неудобно).

На телефоне: **Delta Chat -> Настройки -> Сканировать QR-код** -> навести
на QR. Появится чат с ботом, произойдёт обмен ключами (SecureJoin).
Это единственный момент, когда устанавливается доверие и E2E-шифрование —
без него бот не сможет создавать группы.

Важно: запускать `golub qr` при **остановленном** relay (два процесса не
могут одновременно держать каталог аккаунтов Delta Chat).

## 5. Антиспам Яндекса (на телефоне/в вебе, один раз)

В Яндекс Почте пользователя: **Настройки -> Правила обработки писем** —
создайте правило «письма от адреса бота никогда не считать спамом».
Зашифрованные PGP-письма антиспам любит прятать в «Спам», без правила
мост будет молча «терять» сообщения.

## 6. Запуск под systemd

```bash
sudo cp deploy/golub.service /etc/systemd/system/
# при необходимости поправьте User/WorkingDirectory/ExecStart
sudo systemctl daemon-reload
sudo systemctl enable --now golub
journalctl -u golub -f     # смотреть логи
```

## 7. Проверка работы

1. Напишите себе в Telegram с другого аккаунта (или попросите кого-то) —
   в Delta Chat должна появиться группа с этим диалогом.
2. Ответьте в группе — сообщение должно уйти в Telegram.
3. В личном чате с ботом наберите `статус` — бот ответит состоянием
   и расходом писем за сутки.

## Управление и повседневное

- **Команды в личном чате с ботом** (Delta Chat): `вкл` / `выкл` —
  включить/выключить пересылку (например, выключать дома), `статус` —
  состояние и расход дневного бюджета писем.
- **Лимит писем**: батчер сам придерживает поток (дайджесты, адаптивное
  окно), при исчерпании бюджета группы встают на паузу до новых суток,
  личные идут всегда.
- **Чистка ящика пользователя**: если заполнен `password` в `[user]`,
  relay раз в 6 часов удаляет старые письма моста (только переписку
  с адресом бота, личную почту не трогает).

## Смена ящика бота (например, Яндекс -> mailbox.org)

1. Остановите relay: `sudo systemctl stop golub`.
2. Поменяйте `[bot_email]` в конфиге, поднимите `daily_email_budget`,
   включите `forward_groups` при желании.
3. Очистите привязки чатов (группы пересоздадутся от нового адреса):

```bash
sqlite3 data/bridge.sqlite "DELETE FROM chat_map; DELETE FROM dc_seen;"
```

4. `sudo -u golub .venv/bin/python -m golub init` — настроит новый ящик.
5. `sudo -u golub .venv/bin/python -m golub qr` — новый QR, отсканировать
   телефоном (адрес бота сменился — нужен новый обмен ключами).
6. Правило «не спам» в Яндексе для нового адреса (раздел 5).
7. `sudo systemctl start golub`.

## Перенос с одной машины на другую

Всё состояние живёт в двух местах: `config.toml` и каталог `data/`
(сессия TDLib, аккаунты Delta Chat, SQLite моста). Скопируйте их на новую
машину (при остановленном relay!) — и ни логин Telegram, ни QR повторять
не придётся.

## Частые проблемы

| Симптом | Причина и лечение |
|---|---|
| `UPDATE_APP_TO_LOGIN` при init | старый libtdjson — возьмите из aiotdlib wheel (раздел 1) |
| `incompatible architecture (have 'x86_64', need 'arm64')` | вшитая библиотека не под вашу платформу — заполните `library_path` (раздел 1) |
| `SMTP failed to connect: timed out` | хостер/VPN блокирует SMTP — проверьте порты (раздел 0), попробуйте `smtp_port = 587` |
| Ответы с телефона не доходят | письма пользователя попали в «Спам» ящика бота — в вебе ящика бота добавьте правило «не спам» для адреса пользователя |
| `key-контакт ... ещё не установлен` | телефон не отсканировал QR — раздел 4 |
| Бот молчит, в логах тишина | `journalctl -u golub -n 100`; чаще всего неверный пароль приложения |
