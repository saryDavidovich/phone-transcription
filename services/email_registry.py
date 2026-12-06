"""מרשם כתובות מייל אמיתיות.

מקור האמת: אירועים ש-SendGrid שולח אלינו (Event Webhook) - "delivered" = המייל נמסר לשרת של הנמען,
"bounce"/"dropped"/"blocked" = נדחה. הכתובות עצמן נאספות מכל המקומות במערכת שיש בהם מייל, כדי שהייצוא
יכלול גם את השם והטלפון של מי שהכתובת שייכת לו, וגם כתובות שעוד לא קיבלו מייל מאז שהמעקב התחיל.
"""
import logging
import re
import secrets
from datetime import datetime

log = logging.getLogger(__name__)
EMAIL_RE = re.compile(r'^[^@\s<>"]+@[^@\s<>"]+\.[A-Za-z]{2,}$')
DELIVERED_EVENTS = {'delivered', 'open', 'click'}          # פתיחה/לחיצה = בוודאי נמסר
BAD_EVENTS = {'bounce', 'dropped', 'blocked'}
STATUS_NAME = {'delivered': 'אומתה - מייל נמסר', 'bounced': 'נדחתה', 'unknown': 'טרם אומתה'}


# סיבות דחייה נפוצות (קודי SMTP והודעות של SendGrid) -> הסבר בעברית. הראשון שמתאים קובע.
_REASONS = [
    (r'unsubscrib', 'הנמען הסיר את עצמו מקבלת מיילים'),
    (r'spam ?report|סימן כספאם', 'הנמען סימן מייל קודם כספאם - SendGrid לא שולח אליו יותר'),
    (r'bounced address|previously bounced', 'הכתובת כבר נדחתה בעבר - SendGrid לא שולח אליה יותר (צריך לתקן את הכתובת)'),
    (r'invalid|לא תקינה|syntax', 'הכתובת כתובה בצורה לא תקינה (כנראה טעות הקלדה)'),
    (r'5\.1\.1|user unknown|unknown user|no such user|does not exist|doesn.t exist|not exist|recipient.*(rejected|unknown|not found)|'
     r'address rejected|mailbox not found|no mailbox|invalid recipient|nosuchuser|account.*(not found|does not)',
     'כתובת המייל לא קיימת - אין תיבת דואר כזו (כנראה טעות בשם שלפני @)'),
    (r'5\.1\.2|host.*not found|domain.*(not found|does not exist)|no mx|nxdomain|unrouteable|bad destination',
     'הדומיין לא קיים - החלק שאחרי @ שגוי (למשל gmial במקום gmail)'),
    (r'5\.2\.2|mailbox full|quota|over ?quota|insufficient storage|552',
     'תיבת הדואר של הנמען מלאה - מיילים לא נכנסים עד שיפנה מקום'),
    (r'disabled|inactive|suspended|deactivated|5\.2\.1|mailbox unavailable|mailbox is unavailable',
     'תיבת הדואר לא זמינה - לא קיימת או מושבתת'),
    (r'5\.7\.|spam|blocked|blacklist|block list|policy|reputation|not accepted|denied|נחסם',
     'שרת הדואר של הנמען חסם את המייל (סינון ספאם או מדיניות של השרת)'),
    (r'\b4\d\d\b|4\.\d\.\d|try again|temporar|deferred',
     'תקלה זמנית אצל שרת הנמען - ייתכן שיסתדר מעצמו'),
    (r'bounce|החזיר|554|550|rejected', 'שרת הנמען דחה את המייל'),
]


def reason_he(reason):
    """סיבת דחייה (באנגלית, מ-SendGrid) -> הסבר קצר בעברית."""
    t = (reason or '').strip()
    if not t:
        return ''
    low = t.lower()
    for pat, he in _REASONS:
        if re.search(pat, low):
            return he
    return 'המייל לא נמסר'


def norm(e):
    e = (e or '').strip().lower()
    return e if EMAIL_RE.match(e) else ''


def webhook_token():
    """הסוד שבכתובת ה-Webhook (נוצר פעם אחת ונשמר בהגדרות - לא משתנה מעצמו)."""
    from models import Settings
    from app import db
    row = Settings.query.filter_by(key='sendgrid_events_token').first()
    if row and row.value:
        return row.value
    tok = secrets.token_urlsafe(24)
    if row:
        row.value = tok
    else:
        db.session.add(Settings(key='sendgrid_events_token', value=tok))
    db.session.commit()
    return tok


def _row(email):
    from models import EmailAddress
    from app import db
    r = EmailAddress.query.filter_by(email=email).first()
    if not r:
        r = EmailAddress(email=email, status='unknown', delivered_count=0)
        db.session.add(r)
        db.session.flush()
    return r


def owners_for(email, current_only=False):
    """הבעלים של כתובת אחת (קל - בלי לאסוף את כל המערכת). current_only - רק מי שהכתובת עדיין רשומה אצלו."""
    from models import Customer, CustomerPhone, CustomerContact, Institution, EmailAddress
    from app import db
    e = norm(email)
    out = []
    for c in Customer.query.filter(db.func.lower(Customer.email) == e).all():
        out.append({'type': 'תלמיד מוסד' if c.institution_id else 'לקוח', 'name': c.name or '', 'phone': c.phone or '',
                    'customer_id': c.id})
    for p in CustomerPhone.query.filter(db.func.lower(CustomerPhone.email) == e).all():
        c = Customer.query.get(p.customer_id)
        out.append({'type': 'טלפון נוסף של לקוח', 'name': (c.name if c else '') or '', 'phone': p.phone or '',
                    'customer_id': p.customer_id})
    for k in CustomerContact.query.filter(db.func.lower(CustomerContact.email) == e).all():
        c = Customer.query.get(k.customer_id)
        out.append({'type': 'איש קשר של לקוח', 'name': (k.name or '') + (f' (של {c.name or c.phone})' if c else ''),
                    'phone': (c.phone if c else '') or '', 'customer_id': k.customer_id})
    for i in Institution.query.filter(db.or_(db.func.lower(Institution.email) == e,
                                             db.func.lower(Institution.notify_email) == e)).all():
        out.append({'type': 'מוסד', 'name': i.name or '', 'phone': getattr(i, 'phone', '') or '', 'customer_id': None})
    if not out and not current_only:
        r = EmailAddress.query.filter_by(email=e).first()
        if r and (r.owner_type or r.name):
            out.append({'type': r.owner_type or 'הוסף ידנית', 'name': r.owner_name or r.name or '',
                        'phone': r.owner_phone or r.phone or '', 'customer_id': r.owner_customer_id})
    return out


def notify_bounce(email):
    """כתובת שנדחתה -> הודעה ב"הודעות למנהל" (לשונית טלפון), עם הלקוח, הסיבה בעברית והודעת השרת.
    פעם אחת לכתובת בשבוע (לא מציפים כשאותה כתובת נדחית שוב ושוב)."""
    from datetime import timedelta
    from models import ManagerMessage, EmailAddress
    from app import db
    try:
        e = norm(email)
        r = EmailAddress.query.filter_by(email=e).first()
        if not r:
            return
        since = datetime.utcnow() - timedelta(days=7)
        if ManagerMessage.query.filter(ManagerMessage.source == 'email_bounce', ManagerMessage.email == e,
                                       ManagerMessage.created_at > since).first():
            return
        own = owners_for(e)
        first = next((o for o in own if o.get('customer_id')), own[0] if own else {})
        who = '; '.join(f"{o['name'] or o['phone']} ({o['type']}{', ' + o['phone'] if o['phone'] and o['name'] else ''})"
                        for o in own) or 'הכתובת לא שייכת לאף לקוח במערכת'
        text = (f'✗ מייל ל-{e} לא נמסר: {reason_he(r.bounce_reason)}.\n'
                f'שייכת ל: {who}.\n'
                f'כדאי לעדכן את הלקוח ולתקן את הכתובת בכרטיס שלו.'
                + (f'\n(הודעת השרת: {r.bounce_reason[:200]})' if r.bounce_reason else ''))
        db.session.add(ManagerMessage(phone=(first.get('phone') or '—')[:20], name=(first.get('name') or None) and first['name'][:100],
                                      email=e, source='email_bounce', status='new', transcript=text))
        db.session.commit()
    except Exception as ex:
        db.session.rollback()
        log.warning(f'email bounce notice failed for {email}: {ex}')


def backfill_bounce_notices():
    """פעם אחת: הודעה למנהל על כל כתובת שנדחתה ועדיין בשימוש (הלקוח לא החליף לכתובת אחרת).
    כתובות שירדו מהמערכת - מדלגים. מחזיר (כמה הודעות נוצרו, כמה דולגו כי הוחלפו/הוסרו)."""
    from models import EmailAddress, ManagerMessage
    from app import db
    made = skipped = 0
    for r in EmailAddress.query.filter_by(status='bounced').all():
        if not owners_for(r.email, current_only=True) and not r.manual:
            skipped += 1                       # הבעלים כבר החליף כתובת / הכתובת הוסרה - אין מה לטפל
            continue
        before = ManagerMessage.query.filter_by(source='email_bounce', email=r.email).count()
        notify_bounce(r.email)
        if ManagerMessage.query.filter_by(source='email_bounce', email=r.email).count() > before:
            made += 1
    return made, skipped


def apply_events(events):
    """אירועים מ-SendGrid (רשימת dict). מחזיר כמה עודכנו."""
    from app import db
    n = 0
    newly_bounced = []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        email, kind = norm(ev.get('email')), str(ev.get('event') or '').lower()
        if not email or kind not in DELIVERED_EVENTS | BAD_EVENTS:
            continue
        try:
            at = datetime.utcfromtimestamp(int(ev.get('timestamp')))
        except (TypeError, ValueError, OverflowError):
            at = datetime.utcnow()
        r = _row(email)
        if r.last_event_at and at < r.last_event_at and kind in BAD_EVENTS:
            continue                                  # דחייה ישנה שהגיעה באיחור - לא מבטלת מסירה חדשה יותר
        if kind in DELIVERED_EVENTS:
            if kind == 'delivered':
                r.delivered_count = (r.delivered_count or 0) + 1
            r.status = 'delivered'
            r.first_delivered_at = min(filter(None, [r.first_delivered_at, at]))
            r.last_delivered_at = max(filter(None, [r.last_delivered_at, at]))
            r.bounce_reason = None
        else:
            if r.status != 'bounced':
                newly_bounced.append(email)
            r.status = 'bounced'
            r.bounce_reason = str(ev.get('reason') or ev.get('type') or kind)[:300]
        if not r.last_event_at or at >= r.last_event_at:
            r.last_event, r.last_event_at = kind, at
        n += 1
    db.session.commit()
    for email in dict.fromkeys(newly_bounced):     # התראה למנהל - רק כשכתובת עוברת עכשיו ל"נדחתה"
        notify_bounce(email)
    return n


def sync_suppressions():
    """בדיקה בדיעבד: רשימות הדחייה של SendGrid (כתובות שהחזירו, נחסמו, לא תקינות, סימנו כספאם).
    מחזיר (כמה נדחו, הודעת שגיאה או None)."""
    import os
    import requests
    from app import db
    key = os.environ.get('SENDGRID_API_KEY')
    if not key:
        return 0, 'אין מפתח SendGrid בשרת'
    from datetime import timedelta
    n = 0
    fresh = []
    for path, why in (('bounces', 'החזיר (bounce)'), ('blocks', 'נחסם'), ('invalid_emails', 'כתובת לא תקינה'),
                      ('spam_reports', 'סימן כספאם')):
        offset = 0
        while True:
            try:
                r = requests.get(f'https://api.sendgrid.com/v3/suppression/{path}',
                                 headers={'Authorization': f'Bearer {key}'},
                                 params={'limit': 500, 'offset': offset}, timeout=30)
            except requests.RequestException as e:
                return n, f'החיבור ל-SendGrid נכשל: {type(e).__name__}'
            if r.status_code != 200:
                return n, f'SendGrid החזיר שגיאה {r.status_code} ({path})'
            items = r.json() or []
            for it in items:
                email = norm(it.get('email'))
                if not email:
                    continue
                row = _row(email)
                try:
                    at = datetime.utcfromtimestamp(int(it.get('created')))
                except (TypeError, ValueError, OverflowError):
                    at = None
                if row.status == 'delivered' and row.last_delivered_at and at and row.last_delivered_at > at:
                    continue                          # נמסר אחרי הדחייה - הכתובת תקינה
                # התראה למנהל רק על דחייה חדשה (מהיומיים האחרונים) - לא על כל ההיסטוריה בבדיקה הראשונה
                if row.status != 'bounced' and at and at > datetime.utcnow() - timedelta(days=2):
                    fresh.append(email)
                row.status = 'bounced'
                row.bounce_reason = (why + (f': {it.get("reason")}' if it.get('reason') else ''))[:300]
                if at and (not row.last_event_at or at > row.last_event_at):
                    row.last_event, row.last_event_at = path, at
                n += 1
            db.session.commit()
            if len(items) < 500:
                break
            offset += 500
    for email in dict.fromkeys(fresh):
        notify_bounce(email)
    return n, None


def collect():
    """כל הכתובות במערכת: מייל -> רשימת בעלים [{type, name, phone, customer_id}]."""
    from models import Customer, CustomerPhone, CustomerContact, Institution, CustomerAccount
    from app import db
    out = {}

    def add(email, typ, name, phone, cid=None):
        e = norm(email)
        if not e:
            return
        lst = out.setdefault(e, [])
        key = (typ, cid, phone)
        if not any((o['type'], o['customer_id'], o['phone']) == key for o in lst):
            lst.append({'type': typ, 'name': name or '', 'phone': phone or '', 'customer_id': cid})

    for c in db.session.query(Customer.id, Customer.email, Customer.name, Customer.phone, Customer.institution_id) \
            .filter(Customer.email.isnot(None), Customer.email != '').all():
        add(c.email, 'תלמיד מוסד' if c.institution_id else 'לקוח', c.name, c.phone, c.id)
    cust = {c.id: c for c in db.session.query(Customer.id, Customer.name, Customer.phone).all()}
    for p in CustomerPhone.query.filter(CustomerPhone.email.isnot(None), CustomerPhone.email != '').all():
        c = cust.get(p.customer_id)
        add(p.email, 'טלפון נוסף של לקוח', c.name if c else '', getattr(p, 'phone', '') or (c.phone if c else ''), p.customer_id)
    for k in CustomerContact.query.filter(CustomerContact.email.isnot(None), CustomerContact.email != '').all():
        c = cust.get(k.customer_id)
        add(k.email, 'איש קשר של לקוח', (getattr(k, 'name', '') or '') + (f' (של {c.name or c.phone})' if c else ''),
            c.phone if c else '', k.customer_id)
    for a in CustomerAccount.query.filter(CustomerAccount.google_email.isnot(None)).all():
        c = cust.get(getattr(a, 'customer_id', None))
        add(a.google_email, 'חשבון Google באזור האישי', c.name if c else '', c.phone if c else '',
            getattr(a, 'customer_id', None))
    for i in Institution.query.all():
        for e in (i.email, i.notify_email):
            add(e, 'מוסד', i.name, getattr(i, 'phone', '') or '')
    from models import EmailAddress
    by_phone = {}
    for r in EmailAddress.query.filter_by(manual=True).all():
        ph = re.sub(r'\D', '', r.phone or '')
        if ph and ph not in by_phone:
            by_phone[ph] = Customer.query.filter_by(phone=ph).first()
        c = by_phone.get(ph) if ph else None
        add(r.email, 'הוסף ידנית' + (f' - {r.note}' if r.note else ''), r.name or (c.name if c else ''),
            r.phone or '', c.id if c else None)
    return out


def add_manual(email, name='', phone='', note=''):
    """הוספה ידנית של כתובת (טרם אומתה עד שיימסר אליה מייל). מחזיר (שורה, שגיאה)."""
    from app import db
    e = norm(email)
    if not e:
        return None, 'כתובת מייל לא תקינה'
    r = _row(e)
    r.manual = True
    r.name = (name or '').strip()[:200] or r.name
    r.phone = re.sub(r'[^\d+]', '', phone or '')[:40] or r.phone
    r.note = (note or '').strip()[:300] or r.note
    db.session.commit()
    return r, None


def _snapshot(r, owner, now):
    r.owner_type = (owner.get('type') or '')[:60] or r.owner_type
    r.owner_name = (owner.get('name') or '')[:200] or r.owner_name
    r.owner_phone = (owner.get('phone') or '')[:40] or r.owner_phone
    r.owner_customer_id = owner.get('customer_id') or r.owner_customer_id
    r.last_seen_at = now


def remember_all(owners=None):
    """כל כתובת שקיימת עכשיו במערכת נשמרת במרשם עם הבעלים שלה. כתובת שירדה מהמערכת (לקוח מחק/החליף
    מייל, לקוח נמחק) לא נמחקת מהרשימה לעולם - רק מסומנת מתי ירדה, והבעלים האחרון נשאר."""
    from models import EmailAddress
    from app import db
    owners = owners if owners is not None else collect()
    now = datetime.utcnow()
    reg = {r.email: r for r in EmailAddress.query.all()}
    for email, own in owners.items():
        r = reg.get(email)
        if not r:
            r = EmailAddress(email=email, status='unknown', delivered_count=0)
            db.session.add(r)
            reg[email] = r
        _snapshot(r, own[0], now)
        r.removed_at = None
    for email, r in reg.items():
        if email not in owners and r.owner_type and not r.removed_at:
            r.removed_at = now
    db.session.commit()
    return reg


def _owner_of(obj):
    """בעלים של כתובת לפי האובייקט שממנו היא יורדת (לפני המחיקה/השינוי)."""
    from models import Customer, CustomerPhone, CustomerContact, Institution
    if isinstance(obj, Customer):
        return {'type': 'תלמיד מוסד' if obj.institution_id else 'לקוח', 'name': obj.name, 'phone': obj.phone,
                'customer_id': obj.id}
    if isinstance(obj, (CustomerPhone, CustomerContact)):
        c = Customer.query.get(obj.customer_id) if obj.customer_id else None
        typ = 'טלפון נוסף של לקוח' if isinstance(obj, CustomerPhone) else 'איש קשר של לקוח'
        return {'type': typ, 'name': getattr(obj, 'name', None) or (c.name if c else ''),
                'phone': getattr(obj, 'phone', None) or (c.phone if c else ''), 'customer_id': obj.customer_id}
    if isinstance(obj, Institution):
        return {'type': 'מוסד', 'name': obj.name, 'phone': getattr(obj, 'phone', '') or '', 'customer_id': None}
    return None


_LISTENING = False


def install_listeners():
    """לפני כל שמירה במסד: כתובת מייל שעומדת להימחק או להשתנות (בלקוח, טלפון נוסף, איש קשר, מוסד) -
    נשמרת קודם במרשם עם הבעלים שלה. כך שום כתובת לא הולכת לאיבוד."""
    global _LISTENING
    if _LISTENING:
        return
    _LISTENING = True
    from sqlalchemy import event, inspect as sa_inspect
    from app import db
    from models import Customer, CustomerPhone, CustomerContact, Institution, EmailAddress
    fields = {Customer: ('email',), CustomerPhone: ('email',), CustomerContact: ('email',),
              Institution: ('email', 'notify_email')}
    # active_history: גם כשהלקוח לא נטען מחדש לפני השינוי, הערך הישן נטען - כדי שנדע מה נמחק
    for cls, fs in fields.items():
        for f in fs:
            event.listen(getattr(cls, f), 'set', lambda target, value, old, initiator: None, active_history=True)

    @event.listens_for(db.session, 'before_flush')
    def _keep_emails(session, ctx, instances):
        gone = []
        for obj in list(session.dirty) + list(session.deleted):
            cls = type(obj)
            if cls not in fields:
                continue
            st = sa_inspect(obj)
            for f in fields[cls]:
                if obj in session.deleted:
                    old = [getattr(obj, f, None)]
                else:
                    hist = st.attrs[f].history
                    old = list(hist.deleted or []) if hist.has_changes() else []
                for e in old:
                    e = norm(e)
                    if e:
                        gone.append((e, obj))
            if isinstance(obj, Customer) and obj in session.deleted:
                # לקוח שנמחק - גם הטלפונים הנוספים ואנשי הקשר שלו (נמחקים איתו במסד, בלי לעבור כאן)
                with session.no_autoflush:
                    for sub in (session.query(CustomerPhone).filter_by(customer_id=obj.id).all() +
                                session.query(CustomerContact).filter_by(customer_id=obj.id).all()):
                        e = norm(getattr(sub, 'email', None))
                        if e:
                            gone.append((e, sub))
        if not gone:
            return
        now = datetime.utcnow()
        with session.no_autoflush:
            for e, obj in gone:
                try:
                    own = _owner_of(obj) or {}
                except Exception:
                    own = {}
                r = session.query(EmailAddress).filter_by(email=e).first() or next(
                    (x for x in session.new if isinstance(x, EmailAddress) and x.email == e), None)
                if not r:
                    r = EmailAddress(email=e, status='unknown', delivered_count=0)
                    session.add(r)
                _snapshot(r, own, now)
                r.removed_at = now


def rows(status=None, q=''):
    """שורות לטבלה/לייצוא: מאחד את הכתובות במערכת עם מצב המסירה מ-SendGrid."""
    from models import EmailAddress, OutgoingEmail
    from app import db
    owners = collect()
    reg = remember_all(owners)          # מעדכן את המרשם - כתובות שירדו מהמערכת נשארות עם הבעלים האחרון
    sent_before = {e for (e,) in db.session.query(db.func.lower(OutgoingEmail.to_email))
                   .filter(OutgoingEmail.status == 'sent').distinct().all()}
    out = []
    for email in sorted(set(owners) | set(reg)):
        r = reg.get(email)
        st = r.status if r else 'unknown'
        if status and st != status:
            continue
        own = owners.get(email)
        if not own and r and r.owner_type:          # ירדה מהמערכת - הבעלים האחרון שנשמר
            when = r.removed_at.strftime('%d/%m/%Y') if r.removed_at else ''
            own = [{'type': f'{r.owner_type} · הכתובת הוסרה מהמערכת' + (f' ב-{when}' if when else ''),
                    'name': r.owner_name or '', 'phone': r.owner_phone or '', 'customer_id': r.owner_customer_id}]
        own = own or [{'type': 'לא נמצא במערכת (רק ב-SendGrid)', 'name': '', 'phone': '', 'customer_id': None}]
        line = {'email': email, 'status': st, 'status_name': STATUS_NAME.get(st, st),
                'reason_he': reason_he(r.bounce_reason) if r and st == 'bounced' else '',
                'delivered_count': (r.delivered_count or 0) if r else 0,
                'last_delivered_at': r.last_delivered_at if r else None,
                'bounce_reason': (r.bounce_reason or '') if r else '',
                'sent_before': email in sent_before,
                'manual': bool(r and r.manual),
                'owners': own}
        if q:
            hay = ' '.join([email] + [o['name'] + ' ' + o['phone'] for o in own])
            if q.lower() not in hay.lower():
                continue
        out.append(line)
    return out
