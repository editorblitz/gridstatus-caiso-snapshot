# CAISO Fuel Mix Viewer

Flask app to explore **CAISO generation by fuel type** at 5-minute resolution,
pulled from [GridStatus.io](https://www.gridstatus.io/)'s `caiso_fuel_mix`
dataset. Pick a date range, pull the data, and view it as a stacked-area or
line chart with a per-fuel summary table and CSV download.

Modeled on the sibling `storage-week-gridstatus` app, but scoped to CAISO and
its native 5-minute feed instead of hourly US48 (EIA-930) data.

## What it shows

Fuel categories (all in MW, GridStatus `caiso_fuel_mix` columns):

`solar`, `wind`, `natural_gas`, `nuclear`, `large_hydro`, `small_hydro`,
`geothermal`, `biomass`, `biogas`, `coal`, `batteries`, `imports`, `other`

- **Stacked area** — generation mix over time (like the CAISO supply-trend chart)
- **Lines** — one line per fuel
- **Summary table** — average MW, total MWh, and % of mix per fuel for the period
- **CSV** — wide export, one row per 5-minute interval, one column per fuel

## Free tier

GridStatus's free plan allows **1,000,000 rows/month**. CAISO fuel mix is
288 rows/day (5-min), so a **full year ≈ 105k rows** — you can pull years of
history per month without hitting the cap. Data is fetched on demand for the
range you select and cached in `data/caiso_fuel_mix.db` (SQLite), so re-viewing
a range you've already loaded costs **zero** additional API rows. Today and
yesterday are always refetched because CAISO's feed is still filling in.

## Setup

### Prerequisites
- Python 3.10+
- A GridStatus.io API key

### Install
```
py -3.10 -m pip install -r requirements.txt
```

### Configure
Copy `.env.example` to `.env` and fill in your own GridStatus key:
```
GRIDSTATUS_API_KEY=your_api_key_here
PORT=8765
```
`.env` is gitignored and must never be committed. Each user supplies their own
key — the free tier's 1M-rows/month quota is per account, so a shared key shares
the quota.

### Run
```
py -3.10 app.py
```
or double-click `run.bat`, then open [http://localhost:8765/](http://localhost:8765/).

## Notes

- **Resolution:** native 5-minute. CAISO's published chart looks hourly because
  it's smoothed; this app keeps full 5-min detail (catches solar ramps and
  battery swings). Short windows (a day or two) read best.
- **Timezone:** timestamps are converted to US/Pacific.
- **Negative values:** CAISO reports slightly negative `solar` at night and
  negative `batteries` while charging. These are kept as-is in the CSV but
  clamped to 0 in the stacked chart and excluded from energy totals.
- **History:** CAISO fuel-mix data on GridStatus goes back to ~April 2018.

## Project structure
```
app.py                       - Flask app, GridStatus fetch, SQLite cache, API
data/caiso_fuel_mix.db       - SQLite cache (created on first run)
templates/
  base.html                  - Layout / nav
  caiso_fuel_mix.html        - Chart page (range picker, chart, summary, CSV)
.env                         - API key and port
requirements.txt             - Python dependencies
run.bat                      - Windows launch script
```
