"""Persistent, single-process schedule runner. Start one application worker only."""
import sqlite3, json, time, threading, os, logging, math, secrets, hashlib
from contextlib import closing
from datetime import datetime, date, time as datetime_time, timedelta, timezone
from zoneinfo import ZoneInfo

DB=os.environ.get('SCHEDULE_DB','vitodens-schedules.sqlite3')
TZ=ZoneInfo(os.environ.get('APP_TIMEZONE','Europe/Bucharest'))
LOCK=threading.Lock()
CONSUMPTION_FEATURES = {
    'heating.gas.consumption.heating',
    'heating.gas.consumption.dhw',
}
CONSUMPTION_PERIODS = ('day', 'week', 'month', 'year')
LOGGER = logging.getLogger(__name__)

def connection():
    c=sqlite3.connect(DB,timeout=10)
    c.execute('CREATE TABLE IF NOT EXISTS plans (id INTEGER PRIMARY KEY, owner TEXT, kind TEXT, feature TEXT, command TEXT, param TEXT, daytemp REAL, nighttemp REAL, start TEXT, end TEXT, days TEXT, enabled INTEGER DEFAULT 1, last_slot TEXT DEFAULT "")')
    c.execute('CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, owner TEXT, feature TEXT, command TEXT, param TEXT, target REAL, restore REAL, due REAL, state TEXT DEFAULT "pending", error TEXT DEFAULT "")')
    c.execute('CREATE TABLE IF NOT EXISTS consumption_samples (id INTEGER PRIMARY KEY, owner TEXT NOT NULL, feature TEXT NOT NULL, period TEXT NOT NULL, unit TEXT, read_at TEXT, captured_at TEXT NOT NULL, values_json TEXT NOT NULL)')
    c.execute('CREATE INDEX IF NOT EXISTS consumption_samples_owner_capture ON consumption_samples(owner, captured_at)')
    c.execute('CREATE TABLE IF NOT EXISTS consumption_feature_status (owner TEXT NOT NULL, feature TEXT NOT NULL, supported INTEGER NOT NULL, checked_at TEXT NOT NULL, PRIMARY KEY(owner, feature))')
    c.execute('CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
    c.execute('CREATE TABLE IF NOT EXISTS oauth_transactions (state_hash TEXT PRIMARY KEY, owner TEXT NOT NULL, verifier TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL)')
    c.execute('CREATE INDEX IF NOT EXISTS oauth_transactions_expiry ON oauth_transactions(expires_at)')
    c.commit();return c

def session_secret():
    with closing(connection()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('SELECT value FROM app_state WHERE key=?', ('session_secret',)).fetchone()
        if row:
            c.commit()
            return row[0]
        value = secrets.token_urlsafe(48)
        c.execute('INSERT INTO app_state(key,value) VALUES(?,?)', ('session_secret', value))
        c.commit()
        return value

OAUTH_TRANSACTION_TTL_SECONDS = 600

def save_oauth_transaction(state, owner, verifier, now=None):
    """Persist one short-lived OAuth attempt without storing its public state value."""
    if not all(isinstance(value, str) and value for value in (state, owner, verifier)):
        raise ValueError('OAuth transaction values must be non-empty strings')
    now = int(time.time()) if now is None else int(now)
    state_hash = hashlib.sha256(state.encode('utf-8')).hexdigest()
    expires_at = now + OAUTH_TRANSACTION_TTL_SECONDS
    with closing(connection()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        c.execute('DELETE FROM oauth_transactions WHERE expires_at<=?', (now,))
        c.execute(
            'INSERT INTO oauth_transactions(state_hash,owner,verifier,created_at,expires_at) VALUES(?,?,?,?,?)',
            (state_hash, owner, verifier, now, expires_at),
        )
    return expires_at

def consume_oauth_transaction(state, owner, now=None):
    """Atomically consume a matching, unexpired attempt once for its browser session."""
    if not isinstance(state, str) or not state or not isinstance(owner, str) or not owner:
        return None, 'invalid'
    now = int(time.time()) if now is None else int(now)
    state_hash = hashlib.sha256(state.encode('utf-8')).hexdigest()
    with closing(connection()) as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute(
            'SELECT owner,verifier,expires_at FROM oauth_transactions WHERE state_hash=?',
            (state_hash,),
        ).fetchone()
        if not row:
            c.commit()
            return None, 'not_found'
        stored_owner, pkce_verifier, expires_at = row
        if stored_owner != owner:
            c.commit()
            return None, 'browser_mismatch'
        c.execute('DELETE FROM oauth_transactions WHERE state_hash=?', (state_hash,))
        c.commit()
    if expires_at <= now:
        return None, 'expired'
    return pkce_verifier, 'ok'

def _property_value(properties, name):
    value = properties.get(name)
    if isinstance(value, dict):
        return value.get('value')
    return value

def _consumption_unit(properties, period_data):
    value = period_data.get('unit')
    if value is None:
        value = _property_value(properties, 'unit')
    if isinstance(value, dict):
        value = value.get('value')
    return value if isinstance(value, str) and value else None

def extract_consumption_samples(features, captured_at=None):
    """Extract only the two documented gas-consumption features and numeric period arrays."""
    captured_at = captured_at or datetime.now(timezone.utc).isoformat(timespec='seconds')
    samples = []
    for feature in features if isinstance(features, list) else []:
        if (not isinstance(feature, dict) or feature.get('feature') not in CONSUMPTION_FEATURES
                or feature.get('isEnabled', True) is not True
                or feature.get('isReady', True) is not True):
            continue
        properties = feature.get('properties')
        if not isinstance(properties, dict):
            continue
        for period in CONSUMPTION_PERIODS:
            period_data = properties.get(period)
            if not isinstance(period_data, dict):
                continue
            values = period_data.get('value')
            if not isinstance(values, list) or not values:
                continue
            valid = True
            for value in values:
                try:
                    if type(value) not in (int, float) or not math.isfinite(value):
                        valid = False
                        break
                except OverflowError:
                    valid = False
                    break
            if not valid:
                LOGGER.warning('Skipping invalid %s %s gas-consumption values', feature['feature'], period)
                continue
            read_at = _property_value(properties, period + 'ValueReadAt')
            samples.append({
                'feature': feature['feature'],
                'period': period,
                'unit': _consumption_unit(properties, period_data),
                'read_at': read_at if isinstance(read_at, str) else None,
                'captured_at': captured_at,
                'values': values,
            })
    return samples

def consumption_feature_support(features):
    support = {feature: False for feature in CONSUMPTION_FEATURES}
    for feature in features if isinstance(features, list) else []:
        if isinstance(feature, dict) and feature.get('feature') in CONSUMPTION_FEATURES:
            support[feature['feature']] = (
                feature.get('isEnabled', True) is True and feature.get('isReady', True) is True
            )
    return support

def save_consumption_samples(owner, features, captured_at=None):
    captured_at = captured_at or datetime.now(timezone.utc).isoformat(timespec='seconds')
    samples = extract_consumption_samples(features, captured_at)
    inserted = 0
    available = consumption_feature_support(features)
    with closing(connection()) as c, c:
        for feature in CONSUMPTION_FEATURES:
            c.execute(
                'INSERT OR REPLACE INTO consumption_feature_status(owner,feature,supported,checked_at) VALUES(?,?,?,?)',
                (owner, feature, int(available.get(feature, False)), captured_at)
            )
        for sample in samples:
            values_json = json.dumps(sample['values'], separators=(',', ':'), allow_nan=False)
            latest = c.execute(
                'SELECT unit, read_at, values_json FROM consumption_samples WHERE owner=? AND feature=? AND period=? ORDER BY id DESC LIMIT 1',
                (owner, sample['feature'], sample['period'])
            ).fetchone()
            if latest and latest == (sample['unit'], sample['read_at'], values_json):
                continue
            c.execute(
                'INSERT INTO consumption_samples(owner,feature,period,unit,read_at,captured_at,values_json) VALUES(?,?,?,?,?,?,?)',
                (owner, sample['feature'], sample['period'], sample['unit'], sample['read_at'], captured_at, values_json)
            )
            inserted += 1
    return inserted

def consumption_support(owner):
    with closing(connection()) as c, c:
        return {
            row[0]: bool(row[1])
            for row in c.execute('SELECT feature,supported FROM consumption_feature_status WHERE owner=?', (owner,))
        }

def consumption_history(owner, start, end):
    with closing(connection()) as c, c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            'SELECT feature,period,unit,read_at,captured_at,values_json FROM consumption_samples WHERE owner=? AND captured_at>=? AND captured_at<? ORDER BY captured_at,feature,period,id',
            (owner, start, end)
        )
        return [{
            'feature': row['feature'],
            'period': row['period'],
            'unit': row['unit'],
            'read_at': row['read_at'],
            'captured_at': row['captured_at'],
            'values': json.loads(row['values_json']),
        } for row in rows]

def history_range(start, end):
    """Convert inclusive local calendar dates to a UTC, end-exclusive interval."""
    start_date = date.fromisoformat(start)
    end_date = date.fromisoformat(end)
    if start_date.isoformat() != start or end_date.isoformat() != end or end_date == date.max:
        raise ValueError('Dates must use YYYY-MM-DD and end before the maximum calendar date')
    if start_date > end_date:
        raise ValueError('Start date must not be after end date')
    local_start = datetime.combine(start_date, datetime_time.min, TZ)
    local_end = datetime.combine(end_date + timedelta(days=1), datetime_time.min, TZ)
    return (
        local_start.astimezone(timezone.utc).isoformat(timespec='seconds'),
        local_end.astimezone(timezone.utc).isoformat(timespec='seconds'),
    )

def plans(owner):
    with connection() as c:
        c.row_factory=sqlite3.Row
        return [dict(x) for x in c.execute('SELECT * FROM plans WHERE owner=? ORDER BY id DESC',(owner,))]

def save_plan(owner,d):
    with connection() as c:
        c.execute('INSERT INTO plans(owner,kind,feature,command,param,daytemp,nighttemp,start,end,days) VALUES(?,?,?,?,?,?,?,?,?,?)',(owner,d['kind'],d['feature'],d['command'],d['param'],d['daytemp'],d['nighttemp'],d['start'],d['end'],json.dumps(d['days'])))

def delete_plan(owner,pid):
    with connection() as c:c.execute('DELETE FROM plans WHERE owner=? AND id=?',(owner,pid))

def jobs(owner):
    with connection() as c:
        c.row_factory=sqlite3.Row
        return [dict(x) for x in c.execute('SELECT * FROM jobs WHERE owner=? AND state IN ("pending","failed")',(owner,))]

def boost(owner,d):
    with connection() as c:
        c.execute('INSERT INTO jobs(owner,feature,command,param,target,restore,due) VALUES(?,?,?,?,?,?,?)',(owner,d['feature'],d['command'],d['param'],d['target'],d['restore'],time.time()+d['minutes']*60))

def run_due(execute):
    """execute(owner, feature, command, params); caller handles auth refresh."""
    now=datetime.now(TZ);today=now.weekday();minute=now.strftime('%H:%M');slot=now.strftime('%Y-%m-%d %H:%M')
    with LOCK:
        with connection() as c:
            c.row_factory=sqlite3.Row
            for p in list(c.execute('SELECT * FROM plans WHERE enabled=1')):
                if today not in json.loads(p['days']) or p['last_slot']==slot:continue
                if minute not in (p['start'],p['end']):continue
                value=p['daytemp'] if minute==p['start'] else p['nighttemp']
                try:
                    execute(p['owner'],p['feature'],p['command'],{p['param']:value})
                    c.execute('UPDATE plans SET last_slot=? WHERE id=?',(slot,p['id']))
                except Exception as e:
                    print('Schedule failed',p['id'],str(e)[:150],flush=True)
            for j in list(c.execute('SELECT * FROM jobs WHERE state IN ("pending","failed") AND due<=?',(time.time(),))):
                try:
                    execute(j['owner'],j['feature'],j['command'],{j['param']:j['restore']})
                    c.execute('UPDATE jobs SET state="restored",error="" WHERE id=?',(j['id'],))
                except Exception as e:
                    c.execute('UPDATE jobs SET state="failed",error=? WHERE id=?',(str(e)[:180],j['id']))
            c.commit()

def start(execute):
    def loop():
        while True:
            try:run_due(execute)
            except Exception as e:print('Scheduler:',str(e)[:150],flush=True)
            time.sleep(20)
    threading.Thread(target=loop,daemon=True,name='schedule-runner').start()
