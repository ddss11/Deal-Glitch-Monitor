# Deal Glitch Monitor

Мониторинг глитчей и сильных дилов для **ZIP 34771** (St. Cloud / Lake Nona, FL),
часовой пояс America/New_York.

Работает в GitHub Actions по расписанию: **каждые 2 часа** (если с прошлой проверки
прошло меньше 90 минут, запуск пропускается). Смотрит посты за последние ~3 часа и
присылает отчёт только если что-то прошло фильтр. Ничего не покупает, не заказывает
и никому не пишет.

## Что настроено

- **Перепродажа:** скидка от 35% от обычной цены (глитчи, penny и бесплатное — автоматически),
  ожидаемая чистая прибыль от $50 после 13% eBay и налога 7,5% (локальная продажа
  без комиссии считается отдельной цифрой), максимум 5 позиций.
- **Для дома/себя:** скидка от 40% или глитч/penny/бесплатное, экономия от $30,
  максимум 3 позиции, отдельным блоком.
- **Магазинные дилы (Home Depot, Walmart, Lowe's, Target):** ищется ближайший магазин
  к 34771 в радиусе 15 миль (данные OpenStreetMap), penny-позиция без упоминания
  магазина рядом отбрасывается. Остаток в магазине онлайн не проверяется и в отчёте
  помечается «не проверено» — penny-цена видна только на кассе.
- **Повторы:** один и тот же товар не попадает в отчёт дважды, даже если пришёл из
  нескольких источников с разными формулировками (сравнение по значимым словам
  заголовка без цен и названий магазинов + близкая цена). Уже присланный дил не
  повторяется, пока цена не упадёт ещё более чем на 5%. Состояние — в `state/state.json`.

## Источники

Работают без входа: Slickdeals (frontpage RSS), DealNews (RSS), Reddit r/deals и r/Frugal,
The Krazy Coupon Lady, Deals Finders (RSS), TechBargains (RSS), HighDealRadar (JSON
/api/deals), **ClearanceFinds** (JSON api.clearancefinds.com — Lowe's clearance, цены и
остатки по магазинам) и **Hidden Clearances** (JSON api.hiddenclearances.com). Если
источник недоступен — пропускается молча.

Одежда вынесена в отдельный блок «ОДЕЖДА»: скидка от 60%, экономия от $30
(или бесплатно/глитч), до 3 позиций; в перепродажу одежда не идёт.

Не подключён: dealmoon.com — тяжёлая страница на китайском, где почти всё одежда.

**X (Twitter)** — аккаунты @glitchaddicts, @glitchtoriches, @PriceErrors, @spieltimes,
@dropperdeals, @hiddenclearance читаются через Apify (`apify/twitter-scraper`), если в
Settings → Secrets and variables → Actions добавлен секрет `APIFY_TOKEN` (бесплатный
тариф Apify: https://apify.com, токен в Console → Settings → API & Integrations).
Без токена источник просто пропускается.

**Facebook-группы** (Glitch Community, Home Depot One Cent Items, Home Depot Penny and
Clearance Deals, Walmart Clearance Deals & 90% Discount, Deals Glitches & Free Things,
Glitch Society) без входа не отдаются; их можно подключить тем же Apify-токеном
(актор для Facebook-групп) — код пока не написан.

## Куда приходит отчёт

1. Telegram — если в настройках репозитория (Settings → Secrets and variables → Actions)
   задан `TELEGRAM_BOT_TOKEN` от @BotFather. `TELEGRAM_CHAT_ID` необязателен: скрипт сам
   возьмёт id из последнего сообщения боту (напиши боту `/start` перед запуском проверки)
   или его можно указать вручную.
2. Иначе создаётся issue в этом репозитории (GitHub пришлёт письмо), а текст
   отчёта лежит в `reports/latest.md`.

## Запуск вручную

Actions → «Glitch & deal monitor» → Run workflow (запустится сразу, без проверки времени).
