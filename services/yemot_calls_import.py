"""ייבוא שיחות מיומני ימות המשיח לטבלת call_logs (השלמת התקופה שבה שרת ה-IVR לא דיווח על שיחות).

הפורמט של קבצי היומן בימות לא מתועד אצלנו, לכן הכלי עובד בשלבים:
1. רשימת הקבצים בתיקיית היומנים (GetIVR2Dir).
2. תצוגה מקדימה של קובץ: השורות הראשונות, ואיך הכלי הבין אותן (טלפון / תאריך / שעה / משך).
3. ייבוא - רק אחרי שהמנהל ראה שההבנה נכונה. שיחה שכבר קיימת (אותו טלפון באותה דקה) לא נכפלת.
קבצי ymgr של ימות הם טקסט: שורה לכל רשומה, "שדה#ערך%שדה#ערך%...".
"""
import logging
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger(__name__)
API = 'https://www.call2all.co.il/ym/api'
IL, UTC = ZoneInfo('Asia/Jerusalem'), ZoneInfo('UTC')

PHONE_KEYS = ['phone', 'apiphone', 'callerid', 'caller', 'מספר', 'טלפון', 'מספר_טלפון']
DATE_KEYS = ['date', 'enterdate', 'calldate', 'startdate', 'תאריך']
TIME_KEYS = ['time', 'entertime', 'calltime', 'starttime', 'שעה', 'שעת_כניסה']
END_KEYS = ['exittime', 'endtime', 'שעת_יציאה']
DUR_KEYS = ['totaltime', 'duration', 'seconds', 'calltimeseconds', 'זמן', 'משך']
ID_KEYS = ['apicallid', 'callid', 'call_id']


def token():
    t = os.environ.get('YEMOT_TOKEN', '')
    if not t:
        try:
            from models import Settings
            row = Settings.query.filter_by(key='yemot_token').first()
            t = row.value if row else ''
        except Exception:
            t = ''
    return t


def list_dir(path='/Log'):
    """(תיקיות, קבצים, שגיאה). קובץ: {'name', 'size', 'date'}."""
    t = token()
    if not t:
        return [], [], 'אין בשרת מפתח של ימות (YEMOT_TOKEN)'
    try:
        r = requests.get(f'{API}/GetIVR2Dir', params={'token': t, 'path': f'ivr2:{path}'}, timeout=30)
        d = r.json()
    except Exception as e:
        return [], [], f'הפנייה לימות נכשלה: {type(e).__name__}'
    if str(d.get('responseStatus', '')).upper() not in ('OK', ''):
        return [], [], f'ימות החזירו: {d.get("message") or d.get("responseStatus")}'
    dirs = [x.get('name') or x.get('what', '').rsplit('/', 1)[-1] for x in (d.get('dirs') or []) if isinstance(x, dict)]
    files = []
    for x in (d.get('files') or []) + (d.get('ini') or []):
        if not isinstance(x, dict):
            continue
        name = x.get('name') or str(x.get('what', '')).rsplit('/', 1)[-1]
        files.append({'name': name, 'size': x.get('size') or x.get('fileSize') or '',
                      'date': x.get('mtime') or x.get('date') or ''})
    files.sort(key=lambda f: f['name'])
    return dirs, files, None


def download(path):
    """תוכן קובץ (טקסט) מימות. path - בתוך ivr2, למשל /Log/xxx.ymgr."""
    t = token()
    r = requests.get(f'{API}/DownloadFile', params={'token': t, 'path': f'ivr2:{path}'}, timeout=120)
    r.raise_for_status()
    raw = r.content
    for enc in ('utf-8', 'cp1255', 'latin-1'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', 'replace')


def parse_rows(text):
    """שורות ymgr ("שדה#ערך%שדה#ערך") -> רשימת dict. שורות שאינן בפורמט - מדלגים."""
    rows = []
    for line in (text or '').splitlines():
        line = line.strip()
        if '#' not in line:
            continue
        row = {}
        for part in line.split('%'):
            if '#' in part:
                k, v = part.split('#', 1)
                row[k.strip()] = v.strip()
        if row:
            rows.append(row)
    return rows


def _pick(row, keys):
    low = {k.lower().replace(' ', '_'): v for k, v in row.items()}
    for k in keys:
        if k in low and low[k]:
            return low[k]
    return None


def _parse_dt(date_s, time_s):
    date_s = (date_s or '').strip()
    time_s = (time_s or '').strip()
    for df in ('%d/%m/%Y', '%Y-%m-%d', '%d-%m-%Y', '%d.%m.%Y', '%d/%m/%y'):
        for tf in ('%H:%M:%S', '%H:%M'):
            try:
                return datetime.strptime(f'{date_s} {time_s}', f'{df} {tf}')
            except ValueError:
                continue
    # תאריך ושעה בשדה אחד
    for f in ('%d/%m/%Y %H:%M:%S', '%Y-%m-%d %H:%M:%S', '%d/%m/%Y %H:%M'):
        try:
            return datetime.strptime(date_s, f)
        except ValueError:
            continue
    return None


def _seconds(v):
    if v is None:
        return None
    v = str(v).strip()
    if re.fullmatch(r'\d+', v):
        return int(v)
    m = re.fullmatch(r'(?:(\d+):)?(\d{1,2}):(\d{2})', v)
    if m:
        return int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    return None


def interpret(row):
    """שורה -> {phone, started_il, seconds, call_id} או None אם אין טלפון/זמן."""
    phone = re.sub(r'\D', '', _pick(row, PHONE_KEYS) or '')
    start = _parse_dt(_pick(row, DATE_KEYS), _pick(row, TIME_KEYS))
    if not phone or not start:
        return None
    secs = _seconds(_pick(row, DUR_KEYS))
    if secs is None:
        end_t = _pick(row, END_KEYS)
        if end_t:
            end = _parse_dt(_pick(row, DATE_KEYS), end_t)
            if end:
                if end < start:
                    end += timedelta(days=1)
                secs = int((end - start).total_seconds())
    return {'phone': phone, 'started_il': start, 'seconds': secs, 'call_id': _pick(row, ID_KEYS)}


def preview(path, n=12):
    text = download(path)
    rows = parse_rows(text)
    sample = rows[:n]
    understood = [interpret(r) for r in sample]
    ok = sum(1 for u in (interpret(r) for r in rows) if u)
    return {'path': path, 'lines': len(text.splitlines()), 'rows': len(rows), 'ok': ok,
            'fields': sorted({k for r in rows[:200] for k in r}), 'sample': list(zip(sample, understood)),
            'raw_head': '\n'.join(text.splitlines()[:6])[:2000]}


def import_file(path, since_il=None, until_il=None):
    """מייבא את השורות שהובנו ל-call_logs. מחזיר (נוספו, כבר היו, לא הובנו)."""
    from app import db
    from models import CallLog
    rows = parse_rows(download(path))
    added = existed = bad = 0
    for r in rows:
        u = interpret(r)
        if not u:
            bad += 1
            continue
        if since_il and u['started_il'] < since_il:
            continue
        if until_il and u['started_il'] > until_il:
            continue
        start_utc = u['started_il'].replace(tzinfo=IL).astimezone(UTC).replace(tzinfo=None)
        cid = u['call_id'] or f'ym:{u["phone"]}:{u["started_il"]:%Y%m%d%H%M%S}'
        dup = CallLog.query.filter_by(call_id=cid).first() or CallLog.query.filter(
            CallLog.phone == u['phone'], CallLog.started_at >= start_utc - timedelta(seconds=60),
            CallLog.started_at <= start_utc + timedelta(seconds=60)).first()
        if dup:
            existed += 1
            continue
        db.session.add(CallLog(call_id=cid[:100], phone=u['phone'], started_at=start_utc,
                               ended_at=start_utc + timedelta(seconds=u['seconds']) if u['seconds'] is not None else None,
                               duration_seconds=u['seconds']))
        added += 1
        if added % 500 == 0:
            db.session.commit()
    db.session.commit()
    return added, existed, bad
