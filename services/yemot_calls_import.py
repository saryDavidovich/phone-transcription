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
                k = k.strip()
                # ערך שהכיל %25 מפצל את השורה, ואז שם השדה הבא מתחיל ב-25 (25Phone) - מנרמלים
                if k[:2] == '25' and k[2:3].isalpha() and k[2:] not in row:
                    k = k[2:]
                row.setdefault(k, v.strip())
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
    cid = _pick(row, ID_KEYS)
    if not cid:
        m = re.search(r'ApiCallId[\^=]([0-9a-fA-F][0-9a-fA-F\-]{7,}?)(?=Api|[^0-9a-fA-F\-]|$)', row.get('ApiSend') or '')
        cid = m.group(1) if m else None
    return {'phone': phone, 'started_il': start, 'seconds': secs, 'call_id': cid}


MERGE_GAP = 20  # שניות: שורות רצופות של אותו טלפון בלי מזהה שיחה - אותה שיחה


def group_calls(rows):
    """שורות יומן -> שיחות. ביומן ה-API יש שורה לכל פנייה (כמה בכל שיחה) - מאחדים לפי מזהה השיחה;
    ביומנים אחרים (כניסה/יציאה משלוחה) - מאחדים שורות רצופות של אותו טלפון.
    מחזיר (שיחות, לא הובנו). שיחה: {call_id, phone, start, end} (שעון ישראל)."""
    by_id, loose, bad = {}, [], 0
    for r in rows:
        u = interpret(r)
        if not u:
            bad += 1
            continue
        st = u['started_il']
        en = st + timedelta(seconds=u['seconds'] or 0)
        if u['call_id']:
            c = by_id.get(u['call_id'])
            if c:
                c['start'] = min(c['start'], st)
                c['end'] = max(c['end'], en)
            else:
                by_id[u['call_id']] = {'call_id': u['call_id'], 'phone': u['phone'], 'start': st, 'end': en}
        else:
            loose.append({'call_id': None, 'phone': u['phone'], 'start': st, 'end': en})
    merged = []
    last = {}
    for c in sorted(loose, key=lambda c: (c['phone'], c['start'])):
        p = last.get(c['phone'])
        if p and c['start'] <= p['end'] + timedelta(seconds=MERGE_GAP):
            p['end'] = max(p['end'], c['end'])
        else:
            merged.append(c)
            last[c['phone']] = c
    calls = sorted(list(by_id.values()) + merged, key=lambda c: c['start'])
    for c in calls:
        c['seconds'] = int((c['end'] - c['start']).total_seconds())
    return calls, bad


def preview(path, n=12):
    text = download(path)
    rows = parse_rows(text)
    sample = rows[:n]
    understood = [interpret(r) for r in sample]
    ok = sum(1 for u in (interpret(r) for r in rows) if u)
    calls, _ = group_calls(rows)
    return {'path': path, 'lines': len(text.splitlines()), 'rows': len(rows), 'ok': ok,
            'calls': len(calls), 'first': calls[0]['start'] if calls else None,
            'last': calls[-1]['start'] if calls else None, 'call_sample': calls[-8:][::-1],
            'fields': sorted({k for r in rows[:200] for k in r}), 'sample': list(zip(sample, understood)),
            'raw_head': '\n'.join(text.splitlines()[:6])[:2000]}


def import_file(path, since_il=None, until_il=None):
    """מייבא את השיחות (אחרי איחוד השורות) ל-call_logs ומסנכרן מול הקיימות: שיחה שכבר רשומה (אותו מזהה,
    או אותו טלפון בהפרש של עד דקה) לא נכפלת, ואם חסר לה משך - משלימים אותו. מחזיר (נוספו, כבר היו, שורות שלא הובנו)."""
    from app import db
    from models import CallLog
    calls, bad = group_calls(parse_rows(download(path)))
    calls = [c for c in calls if (not since_il or c['start'] >= since_il) and (not until_il or c['start'] <= until_il)]
    if not calls:
        return 0, 0, bad
    def utc(d):
        return d.replace(tzinfo=IL).astimezone(UTC).replace(tzinfo=None)
    lo, hi = utc(calls[0]['start']) - timedelta(minutes=5), utc(calls[-1]['start']) + timedelta(minutes=5)
    have_ids, have = set(), {}
    for rid, cid, ph, st, dur in db.session.query(CallLog.id, CallLog.call_id, CallLog.phone, CallLog.started_at,
                                                   CallLog.duration_seconds).filter(
            CallLog.started_at >= lo, CallLog.started_at <= hi):
        have_ids.add(cid)
        have.setdefault(ph, []).append((st, rid, dur, cid))
    added = existed = 0
    fill = {}
    for c in calls:
        st = utc(c['start'])
        cid = (c['call_id'] or f'ym:{c["phone"]}:{c["start"]:%Y%m%d%H%M%S}')[:100]
        match = next((h for h in have.get(c['phone'], ()) if h[3] == cid or abs((st - h[0]).total_seconds()) <= 60), None)
        if match or cid in have_ids:
            existed += 1
            # סנכרון: שיחה קיימת בלי משך (למשל השרת לא קיבל את הניתוק) - משלימים מימות
            if match and match[2] is None and c['seconds'] and match[1]:
                fill[match[1]] = c['seconds']
            continue
        db.session.add(CallLog(call_id=cid, phone=c['phone'], started_at=st,
                               ended_at=st + timedelta(seconds=c['seconds']), duration_seconds=c['seconds']))
        have_ids.add(cid)
        have.setdefault(c['phone'], []).append((st, None, c['seconds'], cid))
        added += 1
        if added % 500 == 0:
            db.session.commit()
    for rid, secs in fill.items():
        row = db.session.get(CallLog, rid)
        if row and row.duration_seconds is None:
            row.duration_seconds = secs
            if row.started_at and not row.ended_at:
                row.ended_at = row.started_at + timedelta(seconds=secs)
    db.session.commit()
    return added, existed, bad
