<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/logo-dark.svg">
    <img src="assets/brand/logo-light.svg" width="480" alt="FareBot">
  </picture>
</p>

---

A Telegram bot that watches flight prices for you (Google Flights by default, or Ignav, Duffel, Kiwi, SerpApi, or SearchApi). Search a route, track it until it drops under your budget, or scan a whole region for the best deals from your airport.

<p align="center">
  <img src="assets/price-alert.jpg" width="420" alt="A FareBot price drop alert on an iPhone lock screen: SKG to London, 2 to 15 November">
</p>

<p align="center">
  <img src="assets/demo.gif" width="320" alt="Running /explore from Budapest to Europe: the wizard, a live progress bar, the biggest discounts (€17 to Venice, 83% off), then that flight opened on Google Flights at the same price">
</p>

## What it does

- **`/search`** finds the cheapest flights for a date or a date range and flags fares well below their usual price.
- **`/track`** checks a route every 6, 12 or 24 hours and messages you when it drops under your budget.
- **`/explore`** searches every destination in a region (Europe, Asia, the Greek islands and more) and ranks them by price or by discount.
- **`/digest`** runs an explore search every week and sends you the results at a time you pick.
- **`/mytracks`** lists your trackers and digests. You can edit, pause, share or delete them.

FareBot is meant to be self-hosted for yourself and a few friends. Anyone else who messages it sends you an access request, which you approve or deny with one tap. As the admin you also get `/users` to manage people and `/stats` for usage; by default everyone else can have 3 active trackers and digests and search up to 180 days at a time (see [Admin tools](#admin-tools)). It doesn't need an API key: it reads the same data the Google Flights website shows, using [fast-flights](https://github.com/AWeirdDev/flights) — or you can plug in an API key for Ignav, Duffel, Kiwi, SerpApi, or SearchApi (see [Flight providers](#flight-providers)).

## Setup

Get a bot token from [@BotFather](https://t.me/BotFather) and your user ID from [@userinfobot](https://t.me/userinfobot), then:

```bash
git clone https://github.com/nikosklms/FareBot.git && cd FareBot
cp .env.example .env    # add your token, user ID and timezone
docker compose up -d --build
```

The database is kept in `./data`, and `docker compose logs -f` shows the log. Without Docker, on Python 3.10+:

```bash
pip install -r requirements.txt
python main.py
```

| Variable | Meaning |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Token from @BotFather. |
| `ALLOWED_USERS` | Comma-separated Telegram user IDs with access. The first one is the admin. Changes apply without a restart. |
| `TIMEZONE` | Your [tz database](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) name for digest times, e.g. `Europe/Athens`. Required with Docker. |
| `FAREBOT_DB_PATH` | Optional. SQLite file, `farebot.db` by default. |
| `FLIGHT_PROVIDER` | Optional. `google` by default; see [Flight providers](#flight-providers). |

## Flight providers

Google Flights (`google`, via `fast-flights`) is the default and needs no key. If Google's `/sgsync` verification checks get in the way, you can switch `FLIGHT_PROVIDER` in `.env` to a flight API instead:

| `FLIGHT_PROVIDER` | Required `.env` variables | Notes |
| --- | --- | --- |
| `google` *(default)* | None | Direct Google Flights scraper (no API key). |
| `ignav` | `IGNAV_API_KEY` | Best for `/explore` and digests: one request returns the lowest price of each day for up to 31 days. Optional `IGNAV_MARKET` (`GR` by default) must be a country that pays in EUR. No typical-price baseline, so no discounts. |
| `duffel` | `DUFFEL_API_KEY` | Duffel API v2. The account must bill in EUR: prices in another currency are refused. Searches beyond [1,500 per booking](https://duffel.com/pricing) cost extra, and FareBot never books. |
| `kiwi` | `KIWI_API_KEY` | Kiwi Tequila v2, for existing partners (new ones are by invitation). A tracker's date range is one request; no typical-price baseline. |
| `serpapi` | `SERPAPI_API_KEY` | Google Flights data with typical price ranges. |
| `searchapi` | `SEARCHAPI_API_KEY` | Google Flights data with typical price ranges. |

**Watch your quota.** `/explore` and digests send one search per destination per day: Europe for 30 days is about 1,080, while SerpApi's free plan has 250 a month. So with an API provider, each `/search`, `/explore`, digest or tracker check sends at most `API_MAX_SEARCHES` searches (100 by default). Longer windows are checked on fewer, evenly spread days, and the results of `/search`, `/explore` and digests say so. An explore always checks at least one day per destination. Trackers and digests repeat, so count those too: a 30-day tracker checked every 6 hours is 120 searches a day.

Ignav needs far fewer: Europe for 30 days is about 36 requests, plus one for each deal shown, to find its airline, stops and exact price. A 30-day tracker check is at most 6. Ignav skips whole months instead of single days: with the default limit Europe is fully covered up to 62 days, and beyond that the results name the dates left out. `API_MAX_SEARCHES=400` covers any window. Only a `/search` over a date range still sends one per day. New accounts get [1,000 free requests once](https://ignav.com/pricing), then pay per request.

API providers reuse the same cache, slot scheduler and `Retry-After` backoff, and skip the daily health check so they never spend quota on it. A city with several airports is one request, not one per airport.

## Admin tools

As the admin you can change limits and manage everyone's trackers and digests from the chat.

- **`/limits`** sets how many active trackers and digests people can have (1–20) and how many days ahead they can search (30–330), for everyone or for one person. The defaults are 3 and 180 days. Tap a number or type one. Lowering a limit doesn't pause anything people already have. A digest covers at most 60 days for everyone, you included: it runs every week, and a few long ones at the same hour would get the bot blocked by Google (`DIGEST_MAX_DAYS` in `config.py`).
- **Anyone's trackers and digests**: open a person in `/limits`, or send `/mytracks ID`, to pause, resume, edit or delete theirs. Their limits don't apply to you, and they get a message when you change something.
- **Shortcuts** take the ID shown in `/users`: `/limits ID active 5 days 90`, `/limits everyone days 120`, `/limits ID reset`.

## Shortcuts

Every command walks you through its options with buttons, or takes them in one line:

```text
/search ATH LON 2026-09-01..2026-09-15 direct
/track ATH LON 2026-09-01 150 direct
/explore ATH europe 30 100 10 direct # origin, region, days ahead, budget (0 = any), results
/explore ATH europe 2026-09-01..2026-09-15 # or dates instead of days ahead
/digest ATH europe 30 80 Sunday@15:00 10 direct
```

## How it works

Each search is one request to Google Flights for one route and one day, so a single `/explore` can send hundreds. The bot runs 5 at a time, which comes to about 430 searches a minute without being rate-limited (measured with `tools/benchmark.py`). Long searches run in the background with a progress bar and a Stop button, so the bot keeps answering meanwhile. Repeated searches come from a cache (see [Caching](#caching)). If Google rate-limits the bot, every request pauses for a minute instead of retrying straight away, and the pause doubles (up to 15 minutes) while the blocks continue.

Trackers and digests are scheduled jobs that are reloaded from SQLite on startup.

| Path | Contents |
| --- | --- |
| `bot/handlers/` | One module per command. The wizards share steps from `bot/wizard.py`. |
| `bot/formatting.py` | Message text. |
| `daemon/scheduler.py` | Tracker checks, weekly digests and nightly cleanup. |
| `database/` | SQLite access, models and migrations. |
| `providers/` | Google Flights scraper, optional flight API providers, result cache and request scheduler. |
| `services/` | Deal ranking, airport data, airport name search and progress estimates. |

## Caching

Results are kept for 15 minutes and shared between users, so when two people search the same route and day, or an `/explore` overlaps a tracker, Google is asked once. Prices on Google Flights change a few times a day at most, so a 15-minute-old result is still the price you'd see on the website.

- An identical search that's already running is shared too: the second one waits for the first instead of sending its own request.
- Failed searches aren't cached, and neither are partial ones (e.g. a city where one of its airports couldn't be searched), so the next search tries again.
- A search is only stopped when nobody else is waiting for it, so pressing Stop doesn't cancel someone else's results.
- The cache lives in memory, holds up to 8,000 results (about 100 MB at most) and starts empty after a restart.

## Scheduling

The bot sends 5 requests at a time, and when several jobs compete for them, [`providers/slots.py`](providers/slots.py) uses a **hybrid of shortest-remaining-time-first and round-robin**:

- `/search` and `/explore` go before digests and tracker checks.
- 4 of every 5 slots go to the job with the fewest searches left; the 5th rotates through the rest, so no job stalls.
- A search shared by two jobs runs at the more urgent job's pace (priority inheritance).

In simulations this cut the average wait by about a third against first come, first served. Progress bars follow the same schedule, so their countdowns account for the other jobs.

## Development

```bash
pip install -r requirements-dev.txt
pytest                      # drives the real bot through a fake Telegram API, no token or network needed
pytest -m live              # also runs real Google Flights searches
ruff check .
python -m tools.benchmark   # searches per minute, request times and memory against Google Flights
```

## Limitations

- Google Flights has no public API. If Google changes its page format, searches come back empty until the parser is updated. To catch that early, the bot searches a busy route (and a second if needed) every day at 09:00 (retrying hourly, up to 3 times, if Google can't be reached) and messages the admin if it can't read the results, and once more when it can again. After a restart while it's broken, it checks again within 5 minutes, so you know right away if a fix worked.
- Google limits how fast you can search, so trackers check every 6 hours at most.
- One-way flights only.
- FareBot isn't affiliated with Google. Use it for personal projects.

## Incheon deals and split tickets (this fork)

This fork adds a one-shot alert for fares from Incheon, in Korean and in KRW, posted to one Telegram chat:

```bash
.venv/bin/python -m tools.icn_deals            # search once and post to DEAL_CHAT_ID (General topic unless DEAL_TOPIC_ID)
.venv/bin/python -m tools.icn_deals --dry-run  # search and print the message, post nothing
```

For each destination it shows the cheapest single ticket (and the cheapest nonstop when that's dearer), with the
flight number and a Google Flights link. ("Trinity Airways" is T'way Air's new name: Google reports its flights
under carrier code TW, e.g. TW101.) It then looks for **split tickets**: two separately booked one-way tickets through a hub
(HKG, TPE, BKK, SIN, HND, NRT, PVG, MNL by default) that together cost less than the single ticket.

- Every leg is searched with Google's self-transfer itineraries hidden, so each price is one real ticket.
- The onward leg is only searched for the hubs with the cheapest first legs under the single-ticket price
  (`SPLIT_HUBS_PER_DESTINATION`, 2 by default), when the search budget leaves room for it (see Search budget).
- Pairs are chosen by connection risk first, then price. A pair with less than `MIN_SELF_TRANSFER_HOURS` (3 by
  default, never below 2) on the ground, a change of airport, unknown times, or more than
  `MAX_SELF_TRANSFER_HOURS` is never a candidate.
- The alert labels every split as 자가환승, lists both tickets with their own links, the saving against the
  single ticket, and warns that a missed connection on separate tickets isn't the airline's problem.
- Nothing is sent when most routes couldn't be searched (Google's `/sgsync` check); a blocked search waits out
  the rate-limit pause and retries twice first. After 3 blocks in one run (`MAX_GOOGLE_BLOCKS`) no more
  searches are sent. Requests go one at a time, 6 s apart (`GOOGLE_REQUEST_INTERVAL`, `GOOGLE_CONCURRENCY`).
  Leave at least 10 minutes between runs; after a run full of blocks, an hour or more.
- Only same-day onward flights are tried, so a split whose second ticket leaves after midnight isn't found.

### Search budget

Google Flights answers a burst of requests from one address with its `/sgsync` check, and a run that hits it
loses everything after. So one run sends at most `MAX_SEARCHES_PER_RUN` searches (16 by default), one at a
time, 6 s apart, and is sized to finish inside that.

How 16 was picked (measured 2027-01-01, one home IP):

| Session | Requests before `/sgsync` |
| --- | --- |
| 03:00 run, IP rested | 27 sent, blocked only on the first request |
| 14:07 run, after a pause | about 20 |
| 15:36 probe, sequential 6 s apart, IP busy from a day of testing | 7, then blocked again right after the pause |

27 is the best case and 7 the worst (after about 230 requests of testing that day; a daily run won't do that).
16 leaves about 40% margin on the rested figure. If a daily run logs `blocks=` above 0, lower it.

A run spends the budget in order: one-way fares for every destination, then round trips, then the split-ticket
legs. When it runs out, the rest is skipped quietly: the alert shows what was found and leaves the rest out
(no "blocked" or "budget" notes are sent). Each run ends with one log line,
`RUN SUMMARY searches_sent=… blocks=… completed=yes|no`, also appended to `data/icn_runs.log`, which is
where to look. The daily run is at 03:00 (Google allowed the most then) and posts silently (`DEAL_SILENT=1`).

With the defaults (8 destinations, 16 searches): 8 one-way fares, 4 round trips (2 searches each) and no split
search. The split search only runs with a bigger budget or fewer destinations.

### Round trips

`STAY_NIGHTS=3` with `STAY_NIGHTS_BY_DEST=PAR:6,ROM:6`: a 3-night trip to each Asian destination and 6 nights to
Europe, leaving on the one-way search day (30 days out). For each it prices one round-trip ticket **and** two
one-way tickets, shows the cheaper and says which (왕복 1장 / 편도 2장). Leaving on the one-way day means the
outbound one-way is already searched, so a round trip costs 2 searches instead of 3.

Why so narrow: the earlier 3–7 nights over 40 departure days was 1,600 date pairs, and no run came close to
finishing it. A route's baseline needs the *same kind* of trip observed day after day, so one stay length per
destination (3 nights is the usual short Asian trip; a 3-night Europe trip isn't a real trip) and one
departure day that moves forward daily give each route one comparable observation per day.

When the budget covers only some destinations, they take turns, starting from a different one each day.
Wider windows still work (`DEPART_WINDOW`, `DEPART_WINDOW_DAYS`, `STAY_NIGHTS=3-5`, or explicit
`DEPART_DATES` + `RETURN_DATES`); they're ranked never-priced first, then Thu/Fri/Sat out and Sun/Mon back.

### Destinations

Destinations are managed from the command line:

```bash
.venv/bin/python -m tools.icn_deals dest add FUK CJU
.venv/bin/python -m tools.icn_deals dest remove ROM
.venv/bin/python -m tools.icn_deals dest list
```

The list is kept in `data/icn_destinations.json` (not committed). Until the first change it is
`DESTINATIONS` from `.env`. A code is checked when it's added: airports against the offline IATA list in
[airportsdata](https://github.com/mborsetti/airportsdata) (MIT), and city codes (TYO, OSA, PAR, ROM, SEL,
LON…) against the metropolitan codes Google Flights accepts. Anything else is refused on the spot.

**The always-on bot is not run.** The code for an admin `/icn add|remove|list` command exists in
`bot/handlers/icn.py`, but this deployment never starts `main.py`. It shares its bot token with the Lucidum
alerts, and two programs polling one token take each other's updates. The daily alert
(`python -m tools.icn_deals`) only sends messages and never polls.

### Cheaper than usual

Every run stores what it saw in `data/price_history.db` (SQLite, not committed): route, travel dates,
price, one ticket or two, airline and the time of the run. A route is origin, destination and trip type
(one-way, or a round trip of a given number of nights at the cheaper of one ticket and two one-ways).

**The rule.** A fare is a deal when it is at least 15% under the median of the route's observations from the
last 30 days **and** at or under their 20th percentile. The alert shows the numbers: "평소 45만원대 → 지금
₩361,000 (20% 아래) · 최근 30일 관측 34건의 중앙값 ₩452,300".

Why this rule:
- **Median, not mean.** A handful of holiday or last-minute fares would drag a mean up and make ordinary fares
  look like deals; the median ignores them.
- **Both conditions.** The percentage alone misfires on a route whose prices swing widely (20% under is normal
  there), and the percentile alone misfires on a flat route (its cheapest fifth can be 2% under). Requiring
  both means the fare is rare *and* meaningfully cheaper.
- **All travel dates together.** The owner asked whether a route is cheap compared with usual, not one date;
  and one run sees only a few dates per route, so per-date history would take months to fill.
- **Nothing before 7 days and 7 observations.** Until then the alert says "기준선 수집 중(n일째)" and judges
  nothing. A week is one full cycle of departure weekdays, since the travel date moves a day each run. With
  a daily run from 2027-01-01 and the defaults, one-way fares are judged from 2027-01-08. Round trips need
  7 days on which *that route* was priced; taking turns (4 of 8 a day), that's 2027-01-12 for Tokyo, Osaka
  and Bangkok through 2027-01-17 for Paris and Rome. With 5 destinations every round trip fits daily, and
  they'd be judged from about 2027-01-08 too.
- **Round trips are judged per stay length** (`RT3`, `RT6` in the history): a 6-night Paris trip is never
  compared with a 3-night one.
- **This run never moves its own baseline**, so a cheap fare can't lower the bar it is measured against.
- **No repeats.** After a route is announced it stays quiet for 14 days unless the price falls another 5%
  under the announced one. The route line still shows the numbers, marked as already announced.
- `SEND_MODE=deals` sends only when there's a new deal, for when the runs are scheduled.

These numbers are a starting point, not fitted to data: there was one day of observations when this was
written. Revisit `DEAL_DISCOUNT` and `DEAL_QUANTILE` after a few weeks of history.

**Limits.** There is no seasonality. Fares for Lunar New Year, Chuseok or summer holidays are compared with
the same 30-day pool as ordinary weeks, so a normal holiday fare can look expensive and a busy-season
window can look like a deal once the cheap weeks age out. The baseline also reflects only the dates this tool
happened to search, and Google's prices at the time of each run.

Settings live in `.env` (see the Incheon section of `.env.example`). The code is in `services/icn_scan.py`,
`services/split_ticket.py`, `bot/formatting_ko.py` and `tools/icn_deals.py`. The interactive bot is unchanged
and still answers in English (it isn't run here; see Destinations).

### Credits

The split-ticket pairing in `services/split_ticket.py` is ported from
[split-ticket-finder](https://github.com/jaimebg/split-ticket-finder) by Jaime Barreto, MIT License,
Copyright (c) 2026 Jaime Barreto (full notice in [licenses/split-ticket-finder-LICENSE.txt](licenses/split-ticket-finder-LICENSE.txt)): its connection-risk levels, risk-first pairing and the rule of searching a
hub's onward leg only once the first leg reached it. FareBot itself is by
[nikosklms](https://github.com/nikosklms/FareBot), MIT License.

## License

[MIT](LICENSE)
