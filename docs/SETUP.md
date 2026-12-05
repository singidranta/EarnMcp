# Настройка EarnMcp — по шагам

Всё ниже делается один раз. Модули независимы: можно начать с одного (проще всего `services` или `markets` —
им ничего не нужно) и подключать остальные по мере готовности.

## 0. Установка

```bash
# uv (если нет): https://docs.astral.sh/uv/getting-started/installation/
curl -LsSf https://astral.sh/uv/install.sh | sh

git clone https://github.com/singidranta/EarnMcp.git
cd EarnMcp
uv sync --all-packages
cp config.example.toml config.toml
cp .env.example .env
uv run --all-packages pytest -q          # всё должно быть зелёным
uv run --all-packages earnmcp status     # какие модули загрузились и что им не хватает
```

`config.toml` — настройки (лимиты, режимы, модули). `.env` — секреты. Оба файла в `.gitignore`.

## 1. Подключение к Claude Code

В репозитории уже есть `.mcp.json`. Запусти `claude` в папке проекта и разреши сервер `earnmcp`
(или проверь командой `/mcp`). Подключить к другому проекту/глобально:

```bash
claude mcp add earnmcp -- uv run --all-packages --directory /путь/к/EarnMcp earnmcp
```

Сервер — обычный stdio MCP; его можно подключить и к другим MCP-клиентам, указав ту же команду.

## 2. Бот подтверждений (рекомендуется)

1. Создай бота у [@BotFather](https://t.me/BotFather), получи токен.
2. Узнай свой chat id (например, у [@userinfobot](https://t.me/userinfobot)) и напиши своему боту `/start`.
3. В `.env`:
   ```
   EARN_BOT_TOKEN=123456:ABC...
   EARN_BOT_CHAT_ID=123456789
   ```
4. В `config.toml`: `[notify.telegram_bot] enabled = true`.

Бот присылает запросы на подтверждение с кнопками ✅/❌ и принимает команды
`/pending /status /pnl /stop /resume /mode <модуль> <manual|limits|auto|reset>`.
Команды принимаются только из твоего чата. Без бота подтверждай через `earnmcp approve <id>`.

## 3. Модули

### services — платные задачи (работает сразу)
- Без ключей: ищет баунти на GitHub, проекты Freelancer.com и FL.ru, оценивает их, готовит отклики.
  Отклик выдаётся готовым текстом для ручной вставки.
- `SERVICES_GITHUB_TOKEN` — fine-grained токен с правом Issues: read & write: выше лимиты поиска и
  отправка откликов комментарием (для Algora — `/attempt`).
- `SERVICES_FREELANCER_TOKEN` — OAuth-токен Freelancer.com (scopes `basic advanced`) для ставок через API.
- Настрой `skills` в `[modules.services]` под то, что реально можешь выполнить.
- Подробно: [modules/services/README.md](../modules/services/README.md)

### markets — крипторынки (анализ работает сразу)
- Без ключей: цены, свечи, стаканы, funding, индикаторы, арбитраж, бэктесты, алерты, бумажная торговля.
- Для реальных ордеров: `MARKETS_<БИРЖА>_KEY` / `_SECRET` (для OKX ещё `_PASSWORD`).
  **Создавай ключи только с правом торговли, без права вывода.** Можно начать с тестнета биржи
  (`sandbox = ["binance"]` в конфиге).
- Подробно: [modules/markets/README.md](../modules/markets/README.md)

### telegram_nft — Telegram и перепродажа подарков/NFT
1. На <https://my.telegram.org> → *API development tools* создай приложение, возьми `api_id` и `api_hash`:
   ```
   TELEGRAM_NFT_API_ID=1234567
   TELEGRAM_NFT_API_HASH=0123456789abcdef0123456789abcdef
   ```
2. Перезапусти Claude Code и попроси Claude войти: он вызовет `telegram_nft_login_start(phone)`,
   ты сообщишь код из Telegram (и пароль 2FA, если есть). Сессия хранится в `data/telegram_nft/` с правами 600.
3. Для покупок на аккаунте нужны Stars или TON.
4. Опционально: `TELEGRAM_NFT_TON_MNEMONIC` (TON-кошелёк для Getgems, 24 слова),
   `TELEGRAM_NFT_GETGEMS_API_KEY` (платный ключ getgems.io/public-api), `TELEGRAM_NFT_TONCENTER_API_KEY`.
5. Укажи коллекции для слежения: `watch_collections` в `[modules.telegram_nft]`.

**Лучше использовать отдельный аккаунт Telegram.** Юзербот имеет полный доступ к аккаунту;
агрессивная автоматизация может привести к ограничениям. Подробно: [modules/telegram_nft/README.md](../modules/telegram_nft/README.md)

### creative — AI 3D-модели и цифровые товары
- `CREATIVE_MESHY_KEY` и/или `CREATIVE_TRIPO_KEY` — генерация 3D из текста или картинки.
- `CREATIVE_OPENAI_KEY` — картинки и стикеры (любой OpenAI-совместимый API через `image_base_url`).
- `CREATIVE_GUMROAD_TOKEN` (scopes `edit_products`, `view_sales`) — продажа и аналитика конкурентов.
- `CREATIVE_SKETCHFAB_TOKEN` — витрина моделей (магазин Sketchfab закрыт, только бесплатно).
- Blender (опционально) — в PATH или `blender_path`: чистка, упрощение сетки, экспорт, превью.
- Подробно: [modules/creative/README.md](../modules/creative/README.md)

## 4. Лимиты и режимы

В `config.toml`:

```toml
[money]
mode = "manual"        # глобальный режим по умолчанию
dry_run = true         # ГЛАВНЫЙ ПЕРЕКЛЮЧАТЕЛЬ: true = ничего настоящего не происходит
whitelist = []         # куда разрешены переводы (TON-адреса, tg:<username>)

[money.limits.per_action]   # максимум на одно действие
TON = 5
[money.limits.daily]        # максимум трат в день (UTC)
TON = 20
[money.limits.bankroll]     # максимум чистых трат за всё время
TON = 50

[modules.markets]
mode = "limits"             # режим можно задать каждому модулю
[modules.markets.limits.per_action]
USDT = 20                   # и свои лимиты (действуют вместе с глобальными)
```

Если для валюты нет лимита, режим `limits` спрашивает подтверждение.

## 5. Переход на реальные деньги

1. Погоняй в `dry_run = true`: скажи «зарабатывай», посмотри `earn_pnl(simulated=true)` и журнал.
2. Поставь маленький `bankroll` и `dry_run = false`. Все модули остаются в `manual` — каждое действие подтверждаешь ты.
3. Когда доверяешь модулю — переведи его в `limits` с маленькими лимитами.
4. Стоп-кран в любой момент: `/stop` в боте, `earnmcp stop` или создай файл `data/STOP`.

## 6. Как пользоваться

- **«зарабатывай»** — полный цикл по всем модулям: статус → журнал → возможности → проверка → действия → отчёт.
- **`/mcp__earnmcp__earn <фокус>`** — то же с фокусом («только подарки до 500 Stars», «найди 3 баунти на Python»).
- Можно просить конкретное: «покажи floor Plush Pepe на всех маркетах», «бэктест SMA на TON/USDT за 90 дней»,
  «сгенерируй 3 low-poly модели мечей и подготовь листинг на Gumroad».

Claude ведёт журнал (`earn_journal`) между сессиями — следующий «зарабатывай» продолжит с того же места.

## Частые проблемы

| Симптом | Что делать |
|---|---|
| Модуль в `failed_modules` в `earnmcp status` | Текст ошибки там же; чаще всего не установлены зависимости — `uv sync --all-packages` |
| `not logged in to Telegram` | Попроси Claude войти (`telegram_nft_login_start`) |
| Всё `simulated`, денег не тратится | Так и задумано, пока `[money] dry_run = true` |
| Всё `pending` | Режим `manual`: подтверди в боте или `earnmcp approve <id>` |
| `denied: kill-switch is on` | `/resume` в боте или `earnmcp resume`, удали `data/STOP` |
| `flood_wait` от Telegram | Подожди указанное время, снизь частоту действий |
| Portals возвращает ошибку Cloudflare | Портал блокирует автоматические запросы; остальные маркеты работают |
