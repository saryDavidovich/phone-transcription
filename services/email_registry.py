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


def apply_events(events):
    """אירועים מ-SendGrid (רשימת dict). מחזיר כמה עודכנו."""
    from app import db
    n = 0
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
            r.status = 'bounced'
            r.bounce_reason = str(ev.get('reason') or ev.get('type') or kind)[:300]
        if not r.last_event_at or at >= r.last_event_at:
            r.last_event, r.last_event_at = kind, at
        n += 1
    db.session.commit()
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
    n = 0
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
                row.status = 'bounced'
                row.bounce_reason = (why + (f': {it.get("reason")}' if it.get('reason') else ''))[:300]
                if at and (not row.last_event_at or at > row.last_event_at):
                    row.last_event, row.last_event_at = path, at
                n += 1
            db.session.commit()
            if len(items) < 500:
                break
            offset += 500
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


def rows(status=None, q=''):
    """שורות לטבלה/לייצוא: מאחד את הכתובות במערכת עם מצב המסירה מ-SendGrid."""
    from models import EmailAddress, OutgoingEmail
    from app import db
    owners = collect()
    reg = {r.email: r for r in EmailAddress.query.all()}
    sent_before = {e for (e,) in db.session.query(db.func.lower(OutgoingEmail.to_email))
                   .filter(OutgoingEmail.status == 'sent').distinct().all()}
    out = []
    for email in sorted(set(owners) | set(reg)):
        r = reg.get(email)
        st = r.status if r else 'unknown'
        if status and st != status:
            continue
        own = owners.get(email) or [{'type': 'לא נמצא במערכת (רק ב-SendGrid)', 'name': '', 'phone': '', 'customer_id': None}]
        line = {'email': email, 'status': st, 'status_name': STATUS_NAME.get(st, st),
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
