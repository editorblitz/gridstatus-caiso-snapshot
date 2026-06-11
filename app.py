"""
CAISO Fuel Mix viewer using GridStatus.io data.

Lets you pick a date range and pull CAISO generation by fuel type
(5-minute resolution) from GridStatus's `caiso_fuel_mix` dataset,
rendered as a stacked-area / line chart with a summary table and CSV
download.

Data is fetched on demand for the selected range and cached in a local
SQLite DB, so re-picking a range you've already viewed costs no API rows.

Runs the same way as the sibling storage-week app:  py -3.10 app.py
"""

import io
import logging
import os
import sqlite3
from datetime import date, datetime, timedelta

import pandas as pd
import pytz
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, send_file
from gridstatusio import GridStatusClient

load_dotenv()

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

GRIDSTATUS_API_KEY = os.getenv('GRIDSTATUS_API_KEY', '')
DATASET = 'caiso_fuel_mix'
LOCAL_TZ = pytz.timezone('US/Pacific')

# CAISO native resolution is 5 minutes (288 intervals/day).
INTERVAL_MINUTES = 5
INTERVALS_PER_DAY = 24 * 60 // INTERVAL_MINUTES  # 288

# Earliest CAISO fuel-mix data available from GridStatus (~April 2018).
EARLIEST_DATE = date(2018, 4, 10)
# Don't let a single request pull an unbounded span.
MAX_RANGE_DAYS = 366

# ---------------------------------------------------------------------------
# Fuel definitions  (columns returned by caiso_fuel_mix, all in MW)
# ---------------------------------------------------------------------------

# Stack order, bottom -> top.  Baseload at the bottom, variable renewables and
# imports toward the top, roughly mirroring CAISO's own supply-trend chart.
FUEL_ORDER = [
    'nuclear', 'large_hydro', 'small_hydro', 'geothermal',
    'biomass', 'biogas', 'coal', 'natural_gas',
    'batteries', 'wind', 'solar', 'imports', 'other',
]

FUEL_DISPLAY = {
    'solar':       'Solar',
    'wind':        'Wind',
    'natural_gas': 'Natural Gas',
    'nuclear':     'Nuclear',
    'large_hydro': 'Large Hydro',
    'small_hydro': 'Small Hydro',
    'geothermal':  'Geothermal',
    'biomass':     'Biomass',
    'biogas':      'Biogas',
    'coal':        'Coal',
    'batteries':   'Batteries',
    'imports':     'Imports',
    'other':       'Other',
}

FUEL_COLORS = {
    'solar':       '#FFD700',
    'wind':        '#4CAF50',
    'natural_gas': '#5B9BD5',
    'nuclear':     '#B05CC6',
    'large_hydro': '#1F77B4',
    'small_hydro': '#5DADE2',
    'geothermal':  '#A0522D',
    'biomass':     '#6B8E23',
    'biogas':      '#9ACD32',
    'coal':        '#4A4A4A',
    'batteries':   '#FF8C00',
    'imports':     '#8B2942',
    'other':       '#A9A9A9',
}

# ---------------------------------------------------------------------------
# SQLite persistence (wide: one row per interval, one column per fuel)
# ---------------------------------------------------------------------------

DB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
DB_PATH = os.path.join(DB_DIR, 'caiso_fuel_mix.db')


def _get_conn():
    return sqlite3.connect(DB_PATH)


def init_db():
    """Create the fuel-mix table and the fetched-days bookkeeping table."""
    os.makedirs(DB_DIR, exist_ok=True)
    fuel_cols = ',\n                '.join(f'{f} REAL' for f in FUEL_ORDER)
    with _get_conn() as conn:
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS fuel_mix (
                timestamp_local TEXT PRIMARY KEY,
                {fuel_cols}
            )
        """)
        # Tracks which past days have been fully fetched, so we don't re-hit
        # the API for them.  Recent days are always refetched (live data).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS fetched_days (
                day TEXT PRIMARY KEY
            )
        """)
    logger.info(f"SQLite DB ready at {DB_PATH}")


init_db()


def _complete_days():
    with _get_conn() as conn:
        rows = conn.execute("SELECT day FROM fetched_days").fetchall()
    return {date.fromisoformat(r[0]) for r in rows}


def _mark_days_complete(days):
    if not days:
        return
    with _get_conn() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO fetched_days (day) VALUES (?)",
            [(d.isoformat(),) for d in days],
        )


def save_to_db(df):
    """Upsert a wide DataFrame (timestamp_local + fuel columns) into SQLite."""
    if df.empty:
        return
    cols = ['timestamp_local'] + FUEL_ORDER
    placeholders = ','.join('?' for _ in cols)
    rows = [
        (str(row['timestamp_local']),) + tuple(float(row[f]) for f in FUEL_ORDER)
        for _, row in df.iterrows()
    ]
    with _get_conn() as conn:
        conn.executemany(
            f"INSERT OR REPLACE INTO fuel_mix ({','.join(cols)}) VALUES ({placeholders})",
            rows,
        )
    logger.info(f"Saved {len(rows)} interval rows to SQLite")


def load_range(start_dt, end_dt):
    """Load rows whose local timestamp falls in [start_dt, end_dt) as a DataFrame."""
    with _get_conn() as conn:
        df = pd.read_sql_query(
            f"SELECT timestamp_local, {','.join(FUEL_ORDER)} FROM fuel_mix "
            "WHERE timestamp_local >= ? AND timestamp_local < ? ORDER BY timestamp_local",
            conn,
            params=(str(start_dt), str(end_dt)),
        )
    if not df.empty:
        df['timestamp_local'] = pd.to_datetime(df['timestamp_local'])
    return df


# ---------------------------------------------------------------------------
# GridStatus fetch + transform
# ---------------------------------------------------------------------------

def fetch_caiso_data(start_str, end_str):
    """Fetch raw CAISO fuel mix from GridStatus for [start_str, end_str)."""
    client = GridStatusClient(api_key=GRIDSTATUS_API_KEY)
    logger.info(f"Fetching {DATASET} {start_str} -> {end_str} from GridStatus.io ...")
    df = client.get_dataset(dataset=DATASET, start=start_str, end=end_str)
    logger.info(f"GridStatus returned {len(df)} rows")
    return df


def transform_data(raw_df):
    """Wide UTC -> wide naive-Pacific DataFrame with all FUEL_ORDER columns present."""
    if raw_df is None or len(raw_df) == 0:
        return pd.DataFrame(columns=['timestamp_local'] + FUEL_ORDER)

    ts_col = next((c for c in ['interval_start_utc', 'interval_start', 'period']
                   if c in raw_df.columns), None)
    if ts_col is None:
        raise ValueError(f"No timestamp column in CAISO data. Columns: {list(raw_df.columns)}")

    df = raw_df.copy()
    df[ts_col] = pd.to_datetime(df[ts_col], utc=True)
    df['timestamp_local'] = df[ts_col].dt.tz_convert(LOCAL_TZ).dt.tz_localize(None)

    for fuel in FUEL_ORDER:
        if fuel not in df.columns:
            df[fuel] = 0.0
        df[fuel] = pd.to_numeric(df[fuel], errors='coerce').fillna(0.0)

    out = df[['timestamp_local'] + FUEL_ORDER].copy()
    # Average any DST fall-back duplicates (two UTC intervals -> one local stamp).
    out = out.groupby('timestamp_local', as_index=False)[FUEL_ORDER].mean()
    return out


def ensure_range(start_d, end_d):
    """Make sure the DB covers every day in [start_d, end_d], fetching gaps.

    Past days already in `fetched_days` are skipped.  Today and yesterday are
    always refetched because CAISO data for them is still filling in.
    """
    today = date.today()
    live_days = {today, today - timedelta(days=1)}

    expected = [start_d + timedelta(days=i) for i in range((end_d - start_d).days + 1)]
    complete = _complete_days()
    need = [d for d in expected if d not in complete or d in live_days]
    if not need:
        return

    # Fetch one contiguous span covering all needed days (idempotent upsert).
    fetch_start = min(need)
    fetch_end = max(need)
    raw = fetch_caiso_data(fetch_start.isoformat(), (fetch_end + timedelta(days=1)).isoformat())
    df = transform_data(raw)
    save_to_db(df)

    # Mark every fully-past day in the fetched span as complete.
    newly_complete = [
        fetch_start + timedelta(days=i)
        for i in range((fetch_end - fetch_start).days + 1)
        if (fetch_start + timedelta(days=i)) < today
    ]
    _mark_days_complete(newly_complete)


# ---------------------------------------------------------------------------
# Request helpers
# ---------------------------------------------------------------------------

def _parse_range():
    """Resolve and validate start/end dates from the request.

    Returns (start_d, end_d) or raises ValueError with a user-facing message.
    Defaults to the most recent 2 days when params are absent.
    """
    today = date.today()
    end_raw = request.args.get('end')
    start_raw = request.args.get('start')

    end_d = date.fromisoformat(end_raw) if end_raw else today
    start_d = date.fromisoformat(start_raw) if start_raw else (end_d - timedelta(days=1))

    if start_d > end_d:
        start_d, end_d = end_d, start_d
    if start_d < EARLIEST_DATE:
        start_d = EARLIEST_DATE
    if end_d > today:
        end_d = today
    if (end_d - start_d).days > MAX_RANGE_DAYS:
        raise ValueError(f"Date range too large (max {MAX_RANGE_DAYS} days). Narrow the window.")
    return start_d, end_d


def _summarize(df):
    """Per-fuel energy (MWh) and average power (MW) over the window, plus % of mix."""
    fuels = {}
    total_energy = 0.0
    hours_per_interval = INTERVAL_MINUTES / 60.0
    for fuel in FUEL_ORDER:
        avg_mw = float(df[fuel].mean()) if not df.empty else 0.0
        energy_mwh = float(df[fuel].sum()) * hours_per_interval
        total_energy += max(energy_mwh, 0.0)
        fuels[fuel] = {'avg_mw': round(avg_mw), 'energy_mwh': round(energy_mwh)}
    for fuel in FUEL_ORDER:
        e = fuels[fuel]['energy_mwh']
        fuels[fuel]['pct'] = round(e / total_energy * 100, 1) if total_energy > 0 else 0.0
    return {
        'fuels': fuels,
        'total_energy_mwh': round(total_energy),
        'intervals': int(len(df)),
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route('/')
def index():
    return render_template('caiso_fuel_mix.html')


@app.route('/api/caiso_data')
def api_caiso_data():
    """5-minute CAISO generation by fuel for the selected range."""
    try:
        start_d, end_d = _parse_range()
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    try:
        ensure_range(start_d, end_d)
        # Inclusive of the whole end day.
        df = load_range(start_d, end_d + timedelta(days=1))
        if df.empty:
            return jsonify({'error': 'No CAISO data available for that range.'}), 404

        points = []
        for _, row in df.iterrows():
            point = {'timestamp': row['timestamp_local'].strftime('%Y-%m-%dT%H:%M')}
            for fuel in FUEL_ORDER:
                point[fuel] = round(float(row[fuel]), 1)
            points.append(point)

        return jsonify({
            'points': points,
            'summary': _summarize(df),
            'fuel_order': FUEL_ORDER,
            'fuel_display': FUEL_DISPLAY,
            'fuel_colors': FUEL_COLORS,
            'start': start_d.isoformat(),
            'end': end_d.isoformat(),
            'min_date': EARLIEST_DATE.isoformat(),
            'max_date': date.today().isoformat(),
            'interval_minutes': INTERVAL_MINUTES,
        })
    except Exception as e:
        logger.error(f"caiso_data error: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@app.route('/api/caiso_csv')
def api_caiso_csv():
    """Download the selected range as wide CSV (one column per fuel, MW)."""
    try:
        start_d, end_d = _parse_range()
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    try:
        ensure_range(start_d, end_d)
        df = load_range(start_d, end_d + timedelta(days=1))
        if df.empty:
            return jsonify({'error': 'No CAISO data available for that range.'}), 404

        out = df.copy()
        out['timestamp_local'] = out['timestamp_local'].dt.strftime('%Y-%m-%d %H:%M')
        out['total'] = out[FUEL_ORDER].clip(lower=0).sum(axis=1).round(0)
        out = out[['timestamp_local'] + FUEL_ORDER + ['total']]

        buf = io.StringIO()
        out.to_csv(buf, index=False)
        buf.seek(0)
        return send_file(
            io.BytesIO(buf.getvalue().encode('utf-8')),
            mimetype='text/csv',
            as_attachment=True,
            download_name=f'caiso_fuel_mix_{start_d}_{end_d}.csv',
        )
    except Exception as e:
        logger.error(f"caiso_csv error: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5060))
    debug = os.getenv('FLASK_DEBUG', 'false').lower() == 'true'
    logger.info(f"Starting CAISO Fuel Mix viewer on port {port}")
    app.run(host='0.0.0.0', port=port, debug=debug)
