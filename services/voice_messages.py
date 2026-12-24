"""
הודעות קוליות ללקוחות (פרטית לכל לקוח, או תפוצתית לכל הלקוחות הרשומים).

בכניסה למערכת הלקוח שומע רק הכרזה "יש לך הודעה ממתינה בשלוחה 9" (בלי לעכב אותו) - בכמה כניסות
שנקבע להודעה (repeat_times). ההודעה עצמה נשמעת בכניסה לשלוחה 9, ושם אפשר גם לשמוע שוב.
(ה-IVR: /api/voice-messages/<phone>, /api/voice-messages/announced, /api/voice-messages/listened)

ארבעה מקורות ליצירה בממשק: קובץ שמע שמעלים, הקלטה ישירה בדפדפן, טקסט בקול הקריין
(services/narrator - הקול היציב) - שלושתם מומרים ל-WAV ומועלים לימות, לתיקייה /voice_messages -
או טקסט שימות מקריאים בקול ממוחשב. לכל הודעה: כמה כניסות הלקוח ישמע אותה (repeat_times).
בשמיעה החוזרת בשלוחה 9 יש צפצוף בין הודעה להודעה (beep_path). הודעות נשמרות כתבניות כלליות
(טקסט או הקלטה - VoiceTemplate), לשימוש חוזר אצל כל לקוח ובתפוצה.
"""
import io
import logging
import os
from datetime import datetime, timedelta

import requests

log = logging.getLogger(__name__)

YEMOT_FOLDER = '/voice_messages'
REPLAY_DAYS = 60          # כמה זמן הודעה זמינה לשמיעה חוזרת בשלוחה 9
REPLAY_LIMIT = 5


def to_wav(data, filename=''):
    """כל קובץ שמע (גם מהקלטה בדפדפן - webm/ogg) -> WAV מונו 8kHz 16bit, הפורמט של ימות."""
    from pydub import AudioSegment
    seg = AudioSegment.from_file(io.BytesIO(data))
    seg = seg.set_channels(1).set_frame_rate(8000).set_sample_width(2)
    out = io.BytesIO()
    seg.export(out, format='wav')
    return out.getvalue(), len(seg) / 1000.0


def upload_to_yemot(wav_bytes, path):
    token = os.environ.get('YEMOT_TOKEN', '')
    if not token:
        raise RuntimeError('YEMOT_TOKEN לא מוגדר בשרת')
    r = requests.post('https://www.call2all.co.il/ym/api/UploadFile',
                      data={'token': token, 'path': f'ivr2:{path}', 'convertAudio': 1},
                      files={'file': (os.path.basename(path), io.BytesIO(wav_bytes), 'audio/wav')}, timeout=120)
    try:
        body = r.json()
    except ValueError:
        body = {'raw': r.text[:200]}
    if r.status_code != 200 or str(body.get('responseStatus', '')).upper() != 'OK':
        raise RuntimeError(f'העלאת הקובץ לימות נכשלה ({r.status_code}): {body}')


def _visible_query(customer):
    """ההודעות הפעילות שהלקוח הזה אמור לשמוע: הפרטיות שלו + התפוצתיות."""
    from models import VoiceMessage
    from sqlalchemy import or_
    return VoiceMessage.query.filter(
        VoiceMessage.active.is_(True),
        or_(VoiceMessage.customer_id == customer.id, VoiceMessage.customer_id.is_(None)))


def message_payload(m):
    if m.kind == 'file' and m.yemot_path:
        return {'id': m.id, 'type': 'file', 'path': m.yemot_path.rsplit('.', 1)[0]}
    return {'id': m.id, 'type': 'text', 'text': m.text or ''}


def for_caller(customer):
    """pending - להכריז עליהן בכניסה (לא האזין, ועוד לא הוכרזו מספר הפעמים שנקבע);
    unheard - שעוד לא האזין להן (מושמעות מיד בכניסה לשלוחה 9, מהישנה לחדשה);
    replay - לשמיעה חוזרת בשלוחה 9 (מהחדשה לישנה)."""
    from models import VoiceMessageHeard
    if not customer:
        return {'pending': [], 'unheard': [], 'replay': []}
    msgs = _visible_query(customer).order_by(_order_col()).all()
    # הודעה תפוצתית - רק ללקוחות שכבר היו רשומים כששלחו אותה (מתקשר חדש לא שומע הודעות ישנות)
    joined = customer.created_at
    msgs = [m for m in msgs if m.customer_id is not None or not joined or not m.created_at or joined <= m.created_at]
    rows = {h.message_id: h for h in VoiceMessageHeard.query.filter_by(customer_id=customer.id).all()}
    unheard_m = [m for m in msgs if not (rows.get(m.id) and rows[m.id].listened_at)]
    pending = [message_payload(m) for m in unheard_m
               if ((rows[m.id].announced or 0) if m.id in rows else 0) < max(1, m.repeat_times or 1)]
    since = datetime.utcnow() - timedelta(days=REPLAY_DAYS)
    recent = [m for m in reversed(msgs) if m.created_at and m.created_at >= since][:REPLAY_LIMIT]
    ids = {m.id for m in recent}
    replay = [message_payload(m) for m in recent] + [message_payload(m) for m in unheard_m if m.id not in ids]
    return {'pending': pending, 'unheard': [message_payload(m) for m in unheard_m],
            'replay': replay, 'beep': beep_path()}


# ---------------------------------------------------------------------------
# צפצוף בין הודעה להודעה בשמיעה החוזרת (שלוחה 9): קובץ קצר שנוצר כאן ומועלה לימות פעם אחת
# ---------------------------------------------------------------------------
BEEP_PATH = f'{YEMOT_FOLDER}/beep'
_beep_started = False


def _make_beep():
    from pydub.generators import Sine
    from pydub import AudioSegment
    tone = Sine(880).to_audio_segment(duration=220, volume=-9).fade_in(15).fade_out(40)
    seg = AudioSegment.silent(duration=250) + tone + AudioSegment.silent(duration=350)
    seg = seg.set_channels(1).set_frame_rate(8000).set_sample_width(2)
    out = io.BytesIO()
    seg.export(out, format='wav')
    return out.getvalue()


def beep_path():
    """הנתיב בימות של הצפצוף, או None אם עוד לא הועלה (ההעלאה רצה ברקע פעם אחת)."""
    global _beep_started
    from models import Settings
    row = Settings.query.filter_by(key='voice_beep_uploaded').first()
    if row and row.value == BEEP_PATH:
        return BEEP_PATH
    if not _beep_started:
        _beep_started = True
        import threading
        from flask import current_app
        app = current_app._get_current_object()

        def work():
            try:
                upload_to_yemot(_make_beep(), BEEP_PATH + '.wav')
                with app.app_context():
                    from app import db
                    r = Settings.query.filter_by(key='voice_beep_uploaded').first() or Settings(key='voice_beep_uploaded')
                    r.value = BEEP_PATH
                    db.session.add(r)
                    db.session.commit()
                log.info('voice_messages: הצפצוף הועלה לימות')
            except Exception as e:
                global _beep_started
                _beep_started = False
                log.warning(f'voice_messages: העלאת הצפצוף נכשלה: {e}')
        threading.Thread(target=work, daemon=True).start()
    return None


# ---------------------------------------------------------------------------
# צינתוקים - רק דרך מודול הצינתוקים החינמיים של ימות (phones=tzl:<רשימה>):
# - לכל לקוח רשימה אישית משלו, ובה רק הוא (c<טלפון>). כשהוא מקיש 4 בשלוחה 9, המערכת
#   יוצרת לו (פעם אחת, ובודקת שנוצרה) שלוחת צינתוקים אישית בימות - <TZINTUK_BASE>/<טלפון>,
#   ברירת מחדל 302/<טלפון> - ומעבירה אותו אליה כדי להירשם. צינתוק ללקוח = הרשימה האישית שלו.
# - תפוצה: כל הרשימות האישיות (הרשימה הכללית clients בוטלה).
# לקוח שלא נרשם: צינתוק ישיר למספר (phones=<טלפון>) - ימות גובים עליו יחידות, ובממשק זה מסומן.
# ---------------------------------------------------------------------------
def _digits(v):
    return ''.join(ch for ch in str(v or '') if ch.isdigit())


def tzintuk_base():
    """תיקיית האב של השלוחות האישיות - בתוך שלוחת הצינתוקים הכללית (TZINTUK_BASE, ברירת מחדל 302)."""
    return '/' + (os.environ.get('TZINTUK_BASE') or '302').strip().strip('/')


def personal_list(phone):
    return 'c' + _digits(phone)


def _yemot(method, _timeout=30, **params):
    token = os.environ.get('YEMOT_TOKEN', '')
    if not token:
        raise RuntimeError('YEMOT_TOKEN לא מוגדר בשרת')
    r = requests.post(f'https://www.call2all.co.il/ym/api/{method}', data={'token': token, **params}, timeout=_timeout)
    try:
        return r.json()
    except ValueError:
        return {'responseStatus': 'ERROR', 'message': r.text[:200]}


def _ini_lines(txt):
    return sorted(l.strip() for l in (txt or '').splitlines() if l.strip())


def _ext_ini_ok(folder, want):
    """בודק בימות שקובץ ההגדרות של השלוחה קיים ושהוא בדיוק ההגדרות הרצויות (בלי שורות ישנות)."""
    token = os.environ.get('YEMOT_TOKEN', '')
    try:
        r = requests.get('https://www.call2all.co.il/ym/api/DownloadFile',
                         params={'token': token, 'path': f'ivr2:{folder}/ext.ini'}, timeout=30)
        txt = r.content.decode('utf-8', 'ignore') if r.status_code == 200 else ''
    except Exception:
        return False
    return _ini_lines(txt) == _ini_lines(want)


def _ensure_ext(folder, lst, extra=''):
    """יוצר שלוחת צינתוקים בימות אם צריך (UpdateExtension - UploadTextFile לבד לא יוצר תיקייה),
    וכותב את ההגדרות (ומוחק שורות ישנות). מחזיר שגיאה או None."""
    want = f'type=tzintuk\nlist_tzintuk={lst}\n' + extra
    if _ext_ini_ok(folder, want):
        return None
    created = _yemot('UpdateExtension', path=f'ivr2:{folder}', type='tzintuk', list_tzintuk=lst)
    log.info(f'tzintuk: UpdateExtension {folder}: {created}')
    wrote = _yemot('UploadTextFile', what=f'ivr2:{folder}/ext.ini', contents=want)
    log.info(f'tzintuk: UploadTextFile {folder}/ext.ini: {wrote}')
    if not _ext_ini_ok(folder, want):
        return f'השלוחה {folder} לא נוצרה בימות (UpdateExtension: {created.get("message") or created})'
    log.info(f'tzintuk: נוצרה שלוחה {folder} (רשימה {lst})')
    return None


def prepare_personal(phone, action='add'):
    """שלוחת הצינתוקים האישית של המתקשר (רשימה c<טלפון>):
    add    -> <תיקיית אב>/<טלפון> - תפריט הצינתוקים של ימות (1 הרשמה, 2 הסרה וכו').
    remove -> <תיקיית אב>/<טלפון>/2 - הסרה מיידית, בלי תפריט (tzintuk_type=removing_to_list).
    מחזיר (נתיב או None, שגיאה או None)."""
    from app import db
    from services.customer_phones import find_customer_by_phone
    ph = _digits(phone)
    if len(ph) < 9:
        return None, 'מספר לא מזוהה'
    base = f'{tzintuk_base()}/{ph}'
    lst = personal_list(ph)
    try:
        err = _ensure_ext(base, lst)
        if err:
            return None, err
        if action == 'remove':
            folder = f'{base}/2'
            err = _ensure_ext(folder, lst, 'tzintuk_type=removing_to_list\n')
            if err:
                return None, err
        else:
            folder = base
    except Exception as e:
        return None, f'יצירת השלוחה בימות נכשלה: {e}'
    # ההרשמה עצמה נעשית בתפריט של ימות - השרת לא יודע מה נבחר שם. הסטטוס מתעדכן
    # מימות (sync_tzintuk). כאן רק הסרה מיידית מעדכנת מיד.
    customer = find_customer_by_phone(ph)
    if customer and action == 'remove' and customer.tzintuk_list:
        customer.tzintuk_list = None
        db.session.commit()
    _lists_cache['at'] = 0
    return folder, None


# ---------------------------------------------------------------------------
# סטטוס הרשמה אמיתי - מימות (TzintukimListManagement action=getlists: כל הרשימות + כמה רשומים).
# לקוח רשום = לרשימה האישית שלו (c<טלפון>) יש לפחות מנוי אחד.
# ---------------------------------------------------------------------------
_lists_cache = {'at': 0, 'data': None}


def yemot_tzintuk_lists(max_age=60):
    """{שם רשימה: כמה רשומים}, או None אם ימות לא ענו. נשמר בזיכרון עד דקה."""
    import time
    if _lists_cache['data'] is not None and time.time() - _lists_cache['at'] < max_age:
        return _lists_cache['data']
    try:
        body = _yemot('TzintukimListManagement', _timeout=8, action='getlists')
    except Exception as e:
        log.warning(f'tzintuk getlists failed: {e}')
        return None
    if str(body.get('responseStatus', '')).upper() != 'OK':
        log.warning(f'tzintuk getlists: {body}')
        return None
    data = {}
    for it in body.get('lists') or []:
        try:
            data[str(it.get('listName'))] = int(it.get('subscribers') or 0)
        except (TypeError, ValueError):
            pass
    _lists_cache.update(at=time.time(), data=data)
    return data


def sync_tzintuk(max_age=60):
    """מעדכן לכל הלקוחות את tzintuk_list לפי ימות: רשום -> שם הרשימה, לא רשום -> None.
    מחזיר True אם הסנכרון הצליח."""
    from app import db
    from models import Customer
    from services.customer_phones import find_customer_by_phone
    lists = yemot_tzintuk_lists(max_age)
    if lists is None:
        return False
    active = {name for name, n in lists.items() if n > 0 and name.startswith('c') and name[1:].isdigit()}
    changed = False
    for c in Customer.query.filter(Customer.tzintuk_list.isnot(None)).all():
        if c.tzintuk_list not in active:
            c.tzintuk_list = None
            changed = True
    for name in active:
        c = find_customer_by_phone(name[1:])
        if c and not c.tzintuk_list:
            c.tzintuk_list = name
            changed = True
    if changed:
        db.session.commit()
    return True


def run_tzintuk_list(lst):
    """הפעלת רשימת צינתוקים (מודול החינמי). מחזיר (הצליח?, הודעה)."""
    return _run_tzintuk(f'tzl:{lst}', lst)


def run_tzintuk_paid(phone):
    """צינתוק ישיר למספר - צינתוק רגיל, ימות גובים עליו יחידות (ללקוח שלא נרשם לצינתוקים)."""
    ph = _digits(phone)
    if len(ph) < 9:
        return False, 'מספר לא תקין'
    ok, msg = _run_tzintuk(ph, 'single')
    return ok, (msg + ' (בעלות יחידות)') if ok else msg


def _run_tzintuk(phones, label):
    token = os.environ.get('YEMOT_TOKEN', '')
    if not token:
        return False, 'YEMOT_TOKEN לא מוגדר בשרת'
    lst = label
    params = {'token': token, 'phones': phones, 'TzintukTimeOut': 8}
    caller = (os.environ.get('TZINTUK_CALLER_ID') or '').strip()
    if caller:
        params['callerId'] = caller
    try:
        r = requests.get('https://www.call2all.co.il/ym/api/RunTzintuk', params=params, timeout=30)
        body = r.json()
    except Exception as e:
        log.warning(f'tzintuk {lst} failed: {e}')
        return False, f'הצינתוק נכשל: {e}'
    log.info(f'tzintuk {lst}: {body}')
    if str(body.get('responseStatus', '')).upper() == 'OK':
        return True, 'הצינתוק נשלח'
    return False, f'ימות דחו את הצינתוק: {body.get("message") or body}'


def tzintuk_customer(customer):
    """רשום לצינתוקים - הרשימה האישית שלו (חינם). לא רשום - צינתוק ישיר בעלות יחידות."""
    if not customer:
        return False, 'הלקוח לא נמצא'
    sync_tzintuk(max_age=0)   # סטטוס עדכני מימות לפני שמחליטים חינם / בתשלום
    if customer.tzintuk_list:
        return run_tzintuk_list(customer.tzintuk_list)
    return run_tzintuk_paid(customer.phone)


def tzintuk_everyone_async():
    """תפוצה: כל הרשימות האישיות, ברקע (קריאה לכל רשימה). מחזיר כמה רשימות."""
    import threading
    import time
    from models import Customer
    sync_tzintuk(max_age=0)
    lists = [r[0] for r in Customer.query.with_entities(Customer.tzintuk_list)
              .filter(Customer.tzintuk_list.isnot(None)).distinct().all()]

    def work():
        ok = 0
        for lst in lists:
            if run_tzintuk_list(lst)[0]:
                ok += 1
            time.sleep(0.3)
        log.info(f'tzintuk broadcast: {ok}/{len(lists)} רשימות הופעלו')
    threading.Thread(target=work, daemon=True).start()
    return len(lists)


# ---------------------------------------------------------------------------
# תבניות - כלליות לכל הלקוחות. טקסט, או הקלטה מוכנה (מהקריין / קובץ / הקלטה בממשק)
# ---------------------------------------------------------------------------
def templates():
    """רשימה לתצוגה: [{id, name, text, audio}] (בלי תוכן הקובץ)."""
    from app import db
    from models import VoiceTemplate
    from sqlalchemy.orm import defer
    rows = VoiceTemplate.query.options(defer(VoiceTemplate.file_data)).order_by(VoiceTemplate.id.desc()).all()
    has_audio = {r[0] for r in db.session.query(VoiceTemplate.id).filter(VoiceTemplate.file_data.isnot(None)).all()}
    return [{'id': t.id, 'name': t.name, 'text': t.text or '', 'audio': t.id in has_audio} for t in rows]


def save_template(text, wav=None, name_hint=''):
    """שומר תבנית (נוסח אותו טקסט + אותו סוג - מחליף את הקודמת)."""
    from app import db
    from models import VoiceTemplate
    text = (text or '').strip()
    if not text and not wav:
        return None
    base = text or name_hint or 'הקלטה'
    name = base if len(base) <= 60 else base[:58].rsplit(' ', 1)[0] + '…'
    if wav:
        name = '🔊 ' + name
    for old in VoiceTemplate.query.filter(VoiceTemplate.text == (text or None)).all():
        if bool(old.file_data) == bool(wav):
            db.session.delete(old)
    t = VoiceTemplate(name=name, text=text or None, file_data=wav)
    db.session.add(t)
    db.session.commit()
    return t


def delete_template(tid):
    from app import db
    from models import VoiceTemplate
    t = VoiceTemplate.query.get(int(tid))
    if t:
        db.session.delete(t)
        db.session.commit()


def _order_col():
    from models import VoiceMessage
    return VoiceMessage.created_at.asc()


def _row(customer, mid, phone):
    from app import db
    from models import VoiceMessageHeard
    h = VoiceMessageHeard.query.filter_by(message_id=mid, customer_id=customer.id).first()
    if not h:
        h = VoiceMessageHeard(message_id=mid, customer_id=customer.id, phone=phone, times=0, announced=0)
        db.session.add(h)
    return h


def mark_announced(customer, ids, phone=''):
    """שמע בכניסה את ההכרזה "יש לך הודעה ממתינה בשלוחה 9" עד הסוף."""
    from app import db
    for mid in ids:
        h = _row(customer, mid, phone)
        h.announced = (h.announced or 0) + 1
    db.session.commit()


def mark_listened(customer, ids, phone=''):
    """האזין להודעה עצמה (שלוחה 9)."""
    from app import db
    for mid in ids:
        h = _row(customer, mid, phone)
        h.times = (h.times or 0) + 1
        if not h.listened_at:
            h.listened_at = datetime.utcnow()
    db.session.commit()


def mark_heard(customer, ids, phone=''):
    """(ה-IVR הקודם: שמע את ההודעה בכניסה עד הסוף) = האזין."""
    mark_listened(customer, ids, phone)


def create(customer_id, kind, text='', audio=None, filename='', repeat_times=1):
    """יוצר הודעה. audio - בייטים של קובץ שמע (העלאה/הקלטה). מחזיר את ההודעה או זורק שגיאה."""
    from app import db
    from models import VoiceMessage
    text = (text or '').strip()
    if kind == 'tts' and not text:
        raise ValueError('יש לכתוב את נוסח ההודעה')
    if kind == 'file' and not audio:
        raise ValueError('לא התקבל קובץ שמע')
    wav = secs = None
    if kind == 'file':
        try:
            wav, secs = to_wav(audio, filename)
        except Exception as e:
            raise ValueError(f'לא הצלחנו לקרוא את קובץ השמע ({e})')
        if secs < 0.5:
            raise ValueError('ההקלטה ריקה או קצרה מדי')
    m = VoiceMessage(customer_id=customer_id, kind=kind, text=text or None, file_data=wav, active=True,
                     repeat_times=max(1, min(int(repeat_times or 1), 10)))
    db.session.add(m)
    db.session.flush()
    if kind == 'file':
        m.yemot_path = f'{YEMOT_FOLDER}/{m.id}.wav'
        try:
            upload_to_yemot(wav, m.yemot_path)
        except Exception:
            db.session.rollback()
            raise
    db.session.commit()
    log.info(f'voice_messages: נוצרה הודעה #{m.id} ({kind}, '
             f'{"תפוצתית" if customer_id is None else f"ללקוח {customer_id}"}{f", {secs:.0f} שניות" if secs else ""})')
    return m
