# EarnMcp

**MCP-сервер, через который Claude зарабатывает деньги** — на перепродаже Telegram-подарков и TON NFT,
на крипторынках, на продаже AI-3D-моделей и цифровых товаров и на платных задачах (баунти, фриланс).
Скажи Claude **«зарабатывай»** — он сам проверит модули, найдёт возможности, перепроверит их,
будет действовать в пределах твоих лимитов, вести журнал и отчитается о прибыли.

> *English:* an MCP server that lets Claude make money — Telegram gifts / TON NFT reselling, crypto market
> analysis and trading, AI-generated 3D assets, paid tasks. Every money move goes through a guard with
> dry-run, approval modes, limits, bankroll and a kill-switch. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

⚠️ **Это не финансовый совет и не гарантия прибыли.** Торговля и перепродажа — это риск потерь.
Начинай в режиме симуляции и с маленьким банком. Автоматизация аккаунтов может нарушать правила площадок —
читай раздел «Риски» в README каждого модуля.

---

## Что умеет

| Модуль | Что делает | Инструменты |
|---|---|---|
| [`telegram_nft`](modules/telegram_nft/README.md) | Вход в твой Telegram (юзербот), чаты/каналы; Telegram Gifts (маркет Telegram, Portals), Getgems/TON; floor, история цен, спреды, поиск недооценённых лотов, покупка и перепродажа | 37 |
| [`markets`](modules/markets/README.md) | Данные Binance/Bybit/OKX (ccxt) и TON DEX (TonAPI, STON.fi, DeDust); индикаторы, арбитраж, funding, бэктесты, алерты; бумажная и реальная спот-торговля | 25 |
| [`creative`](modules/creative/README.md) | «Forma»: генерация 3D-моделей нейросетями (Meshy, Tripo), обработка в Blender/trimesh, картинки и стикерпаки, каталог, продажа на Gumroad | 24 |
| [`services`](modules/services/README.md) | Платные задачи с GitHub-баунти (Algora), Freelancer.com, FL.ru; скоринг, отклики, учёт заказов и оплат | 14 |
| ядро `earn_*` | статус, общие возможности, P&L, журнал, подтверждения, стоп-кран, сценарий «зарабатывай» | 11 |

## Безопасность денег

Каждая операция с деньгами проходит через **guard**:

```
стоп-кран → переводы только на whitelist → общий банк (bankroll) → режим модуля
   manual  — каждое действие ждёт твоего подтверждения
   limits  — сам в пределах лимитов (на сделку / в день), выше — подтверждение
   auto    — сам в пределах банка
dry_run (по умолчанию ВКЛ) — настоящие операции не выполняются, всё симулируется
```

- Подтверждаешь **ты**: кнопками в Telegram-боте или командой `earnmcp approve <id>`. Claude не может подтверждать свои сделки, снять стоп-кран или ослабить режим — только ужесточить.
- Обязательства без цены (отклик на заказ, взять работу) подтверждаются всегда, в любом режиме.
- Ключи бирж — только без права вывода. Секреты лежат в `.env`, маскируются в логах и не возвращаются инструментами.
- Всё пишется в журнал действий и учёт денег (`earn_pnl`, `earn_ledger`), реальное и симулированное отдельно.

## Быстрый старт

Нужны Python 3.12+, [uv](https://docs.astral.sh/uv/) и [Claude Code](https://claude.com/claude-code).

```bash
git clone https://github.com/singidranta/EarnMcp.git
cd EarnMcp
uv sync --all-packages
cp config.example.toml config.toml     # лимиты, режимы, модули
cp .env.example .env                   # ключи (можно пока пустые)
uv run --all-packages pytest -q        # тесты
claude                                 # в папке проекта; разреши сервер earnmcp
```

Сервер уже прописан в [`.mcp.json`](.mcp.json). В Claude Code напиши **«зарабатывай»**
(или `/mcp__earnmcp__earn` с фокусом, например `/mcp__earnmcp__earn только services`).

Подробная настройка каждого модуля, бота подтверждений и перехода на реальные деньги — **[docs/SETUP.md](docs/SETUP.md)**.

## Управление (человеческая сторона)

```bash
uv run --all-packages earnmcp status        # модули, режимы, лимиты, балансы
uv run --all-packages earnmcp pending       # что ждёт подтверждения
uv run --all-packages earnmcp approve <id>  # подтвердить
uv run --all-packages earnmcp reject <id>   # отклонить
uv run --all-packages earnmcp pnl [--simulated]
uv run --all-packages earnmcp stop | resume # стоп-кран (или файл data/STOP)
```

Telegram-бот подтверждений: кнопки ✅/❌ и команды `/pending /status /pnl /stop /resume /mode`.

## Устройство

```
core/                 ядро: MCP-сервер, guard, учёт, подтверждения, хранилище, планировщик
modules/<name>/       модули-плагины, по одному на направление
modules/_template/    шаблон нового модуля
scripts/new_module.py создать модуль из шаблона
docs/                 SETUP (настройка), ARCHITECTURE (для разработчиков), MODULE_GUIDE, DIRECTIONS
```

Новый модуль: `uv run python scripts/new_module.py <name>` → [docs/MODULE_GUIDE.md](docs/MODULE_GUIDE.md).
Правила для AI-агентов, развивающих проект: [CLAUDE.md](CLAUDE.md).

## Статус

Ядро и все модули покрыты тестами (фейковые клиенты, записанные ответы API, без сети). Чтение публичных данных
(биржи, TON DEX, баунти, фриланс-биржи) проверено вживую. **Реальные платежи** (покупка подарков, подпись TON,
ордера с ключами, загрузка на Gumroad, Blender-скрипт) вживую ещё не проверялись — первые сделки делай маленькими
и в режиме `manual`. Ограничения каждого модуля описаны в его README.

## Лицензия

[MIT](LICENSE)
