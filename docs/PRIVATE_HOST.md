# Автоторговля на личном Linux-хосте

Две пользовательские службы systemd рассчитаны на постоянно включённый компьютер или сервер владельца. Первая опрашивает рынок и публикует бумажный терминал на `127.0.0.1:8765`. Вторая самостоятельно проверяет сигналы, сопровождает свои реальные спотовые позиции и сверяет заявки с Binance Kazakhstan. Рыночная история, настройки и журналы SQLite обеих служб лежат на постоянном локальном диске в `~/.local/state/kontur`. Публичные Render и GitHub Pages работают отдельно.

## Подготовить хост

Используйте Linux с systemd, Python 3.12, синхронизацией времени и отдельной учётной записью владельца. Отключите автоматический сон хоста. Команды ниже выполняются от этой учётной записи. Шаблоны ожидают проект в `~/ai-trading-agent`.

```sh
git clone https://github.com/wwezzy/ai-trading-agent.git "$HOME/ai-trading-agent"
cd "$HOME/ai-trading-agent"
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
umask 077
install -d -m 700 "$HOME/.config/kontur" "$HOME/.config/systemd/user" "$HOME/.local/state/kontur"
touch "$HOME/.config/kontur/trading.env"
chmod 600 "$HOME/.config/kontur/trading.env"
install -m 644 scripts/systemd/kontur-*.service "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
```

В приватном редакторе на хосте заполните `~/.config/kontur/trading.env`. Для каждой строки используйте формат `ИМЯ=значение`. Нужны `BINANCE_KZ_ACCOUNT_UID`, `BINANCE_KZ_TRADE_KEY` и `BINANCE_KZ_TRADE_SECRET`. В Binance KZ ключу требуется право спотовой торговли, вывод и переводы должны быть отключены. Файл читает служба реального исполнителя. Проверить права файла без просмотра содержимого можно командой `stat -c '%a %U' "$HOME/.config/kontur/trading.env"`. Ожидается режим `600` и имя владельца.

## Указать бюджет и включить службу

Подготовьте приватный профиль до запуска реального исполнителя.

```sh
cd "$HOME/ai-trading-agent"
.venv/bin/python -m backend.app.owner --state "$HOME/.local/state/kontur" configure
systemctl --user enable --now kontur-scan.service
systemctl --user status kontur-scan.service
```

Команда настройки сохраняет файл `~/.local/state/kontur/owner-funding.json`. Введите выделенный капитал в тенге (`funding_kzt`), абсолютный дневной предел потери (`daily_ceiling_kzt`) и фактические USDT для этой программы по квитанции (`funded_usdt`). Профиль `qualified` использует допуск по форвардному протоколу. Профиль `signal` позволяет вход по положительному сигналу при соблюдении торговых и риск-лимитов. Сверьте выбранный режим и суммы с сохранённым профилем. На действующей установке сохраните исходный журнал распределения капитала.

Чтобы службы продолжали работать после выхода из системы и поднимались при загрузке, включите linger для этой учётной записи. В зависимости от настроек Linux операция может потребовать администратора хоста. [Руководство loginctl](https://www.freedesktop.org/software/systemd/man/latest/loginctl.html)

```sh
loginctl enable-linger "$USER"
loginctl show-user "$USER" -p Linger
```

**Следующая команда включает отправку реальных заявок** по сохранённому профилю при появлении подходящего сигнала.

```sh
systemctl --user enable --now kontur-auto.service
systemctl --user status kontur-auto.service
journalctl --user -u kontur-auto.service -n 30 --no-pager
cd "$HOME/ai-trading-agent"
.venv/bin/python -m backend.app.execution.live_runner --state "$HOME/.local/state/kontur" status
```

Проверяйте время последнего цикла, фактическое состояние заявок и остатки. После аварийного завершения systemd повторяет запуск через 30 секунд. Если рыночный источник или биржа недоступны, защитный выход может задержаться. При остановленном хосте программа не обслуживает стопы. [Устройство исполнителя](LIVE_RUNNER.md) · [Восстановление службы systemd](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html)

## Остановить или перенести

Для штатного завершения запретите новые входы и оставьте исполнителю время сверить заявки и закрыть его позицию.

```sh
cd "$HOME/ai-trading-agent"
.venv/bin/python -m backend.app.execution.live_runner --state "$HOME/.local/state/kontur" stop
.venv/bin/python -m backend.app.execution.live_runner --state "$HOME/.local/state/kontur" status
```

Проверьте закрытие в журнале и в кабинете Binance. Когда собственная позиция закрыта и ожидающих заявок нет, выполните `systemctl --user disable --now kontur-auto.service kontur-scan.service`. Остановка процесса сама по себе оставляет уже купленные активы на бирже.

При переносе остановите процессы, работающие с этим каталогом, на старом хосте, сохраните **весь** каталог состояния и перенесите его по защищённому каналу на новый личный хост. Защитите каталог и файл ключей теми же правами. Запускайте единственный реальный исполнитель после сверки последнего известного состояния с биржей. При аварии с открытой позицией восстановите актуальный журнал и исходный бюджет для сопровождения этой позиции. Старую резервную копию с неподтверждённым состоянием нельзя использовать для отправки новых заявок. [Резервное копирование и эксплуатация](OPERATIONS.md)
