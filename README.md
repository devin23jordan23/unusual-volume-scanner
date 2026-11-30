# Unusual Volume Scanner

Standalone Schwab-powered scanner for fresh volume ignition and sustained directional price expansion. Alerts are sent to a dedicated Discord webhook.

Runtime hours follow the NYSE holiday calendar, including 1:00 p.m. early closes, so closed-market and shortened-session snapshots cannot generate stale alerts.

SPX is included using Schwab's `$SPX` index prices and levels. Because the index has no share volume, its volume profile, RVOL, and volume-weighted calculations use time-aligned SPY share volume; dollar liquidity uses SPY price. SPX alerts identify index movement, not an option contract. The lotto scanner evaluates SPXW/SPX contracts separately.

## Signal Model

The scanner runs two parallel detection lanes:

- Volume ignition combines time-of-day and local RVOL, dollar liquidity, and fresh ATR-normalized movement. Unusual volume without matching movement becomes a silent backend candidate for up to five minutes; it reaches Discord only if price confirms.
- Directional expansion combines 5/10/15/30-minute ATR displacement, consecutive directional bars, path efficiency, observed VWAP, active range-edge position, and new-high/new-low recency. Volume improves this lane's score but is not required.
- During the first ten minutes, a liquid 0.65% range-edge drive can confirm from percentage expansion even when a temporarily inflated daily ATR would understate the move. Later multi-window level breaks use weighted structure so a tiny miss on one threshold does not veto the setup.
- Liquid mega-cap trends can also confirm on a fresh percentage acceleration inside an established 30-minute move. This route still requires elevated time-of-day and local volume, directional efficiency, VWAP alignment, an active fresh range edge, and an aligned latest minute, so low-ATR orderly trends are not mistaken for idle high-volume names.
- SPY, SPX, QQQ, and IWM have a separate sustained-index route for orderly stair-step trends that may never print one oversized five-minute candle. It requires aligned 5/10/15/30-minute displacement, efficient paths, consecutive directional bars, VWAP and active-edge confirmation, a fresh extreme, and current continuation; volume remains conviction rather than a mandatory burst.
- Liquid individual stocks have a stricter version of the same route. A stock must align across every 5/10/15/30-minute window, maintain efficient 5- and 10-minute paths, print consecutive directional bars, remain on the correct side of VWAP at a fresh range edge, and still be extending in the latest minute; this catches orderly GOOGL-style trends without treating volume alone as actionable.
- The daily-range edge remains the normal quality gate, but a strong local-structure exception catches movers rebuilding inside a wider morning range. It requires a fresh rolling 30-minute high or low plus substantial aligned 5/10/15/30-minute displacement, very high path efficiency, four or more directional bars, VWAP alignment, liquidity, and current continuation.
- A large move concentrated in an already-completed candle is withheld when the current one-minute continuation is weak and local volume is below normal, preventing late alerts after an exhausted spike.
- SPY, SPX, IWM, and QQQ use a dedicated market-index momentum route based on aligned 5/10/15-minute percentage movement, self-relative speed, directional efficiency, liquidity, and fresh range-edge pressure rather than stock-sized ATR thresholds.
- Mapped large-cap alerts receive a ranking boost when their industry or sector ETF confirms the direction or leads SPY over the same five-minute window. Sector context never blocks an otherwise valid mover.
- Confirmed alerts are ranked higher when their move crosses previous-day, premarket, intraday, multiday, or round-number levels. Crossed levels appear in Discord, while the absence of a key-level cross never blocks a valid mover.

The first impulse arms a short-lived candidate. Continued direction confirms it, sends one alert, and keeps the move active without repeating. A symbol only rearms after consolidation and a meaningful new level break, or after a meaningful reversal.
Confirmed movers from the same 30-second scan are sent in Discord messages containing up to three embeds. Overflow is sent immediately in additional groups, so batching never caps, delays, or drops alerts.
Discord delivery applies an actionable-quality layer after detection: real absolute movement and clean expansion are required, with levels and sector alignment used as confluence rather than standalone permission. Midday requires confirmed expansion and afternoon requires a fresh exceptional impulse or sustained trend. The full detector remains active, and candidate-only, delivered, and suppressed signals are written to `alert_outcomes.sqlite3` with 5/15/30/60-minute MFE and MAE tracking for evidence-based review.
After the close, the scanner writes a dated JSON review under `data/daily_reviews/`. It compares candidate-only, delivered, and suppressed signals and groups results by detection lane, sector confirmation, key-level confluence, and time of day.

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -m app.main
```

Environment variables are not loaded automatically from `.env`; export them in your shell or configure them in Railway.

## Required Railway Variables

```text
SCHWAB_CLIENT_ID=
SCHWAB_CLIENT_SECRET=
SCHWAB_REFRESH_TOKEN=
DISCORD_UNUSUAL_VOLUME_WEBHOOK=
SCANNER_TIMEZONE=America/New_York
DATA_DIR=/app/data
```

Mount a persistent Railway volume at `/app/data`. Historical profiles, refreshed Schwab tokens, and alert cooldown state are stored there.

For browser authorization, temporarily set `SCHWAB_AUTH_SETUP_KEY`, deploy with a public Railway domain, and open `/schwab-auth`. Remove the setup key after authorization.

## Tuning

See `.env.example` for all `UVS_*` controls. The core universe is maintained in `app/config.py`; `UVS_IN_PLAY` can add temporary names without allowing stale Railway variables to remove core symbols. Stale volume-only conditions cannot alert after the opening window, while fresh directional expansion can alert without elevated RVOL.
Confirmed alerts are unlimited and cannot be capped by a deployment variable.
New listings without completed historical sessions use a temporary self-relative intraday profile until a normal volume and ATR profile is available.
`UVS_MIN_SECTOR_RELATIVE_SPY_PCT` controls the minimum five-minute sector-versus-SPY performance gap used to label a sector as leading; the default is `0.10` percentage points.

## Tests

```bash
python3 -m unittest discover -s tests
```
