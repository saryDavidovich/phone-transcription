"""
אימות כניסה / הרשמה לאזור האישי בשיחה למערכת הטלפונית.

הרעיון: מי שמחזיק בטלפון של החשבון הוא בעל החשבון. לכן:
* נרשם / נכנס עם מספר טלפון - מתקשר מהמספר הזה למערכת, ובתחילת השיחה מקיש 1 לאישור.
* נכנס עם מייל (או Google) והמייל רשום בחשבון קיים - מאמת פעם אחת בשיחה מאחד ממספרי החשבון.
  מייל שרשום בכמה חשבונות - כל חשבון נפתח רק אחרי שאומת בשיחה מאחד המספרים שלו.

הבקשה קשורה לדפדפן שפתח אותה (אסימון אקראי בסשן, אצלנו רק הגיבוב) - אישור בטלפון פותח
את הכניסה רק בדפדפן הזה. בקשה תקפה 20 דקות.
ה-IVR רואה את הבקשה דרך /api/customer/<phone> (phone_link עם kind='login') ומאשר ב-/api/phone-link/confirm.
מופעל יחד עם "אימות טלפון בשיחה" (המתג phone_link_ivr_on); הטלפון של המנהל תמיד מורשה, לבדיקות.
"""
import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta

log = logging.getLogger(__name__)
MINUTES = 20
SYSTEM_NUMBER = '033131795'
SYSTEM_NUMBER_DISPLAY = '03-3131795'


def _h(tok):
    return hashlib.sha256(('pv|' + (tok or '')).encode()).hexdigest()


def mask_phone(p):
    p = p or ''
    return p if len(p) < 7 else p[:3] + '•' * (len(p) - 6) + p[-3:]


def enabled_for(phone=None):
    from services import phone_link as PL
    return PL.enabled_for(phone)


def feature_on():
    """האם אימות בשיחה פתוח לכולם (לא רק לטלפון של המנהל)."""
    from services import phone_link as PL
    return PL.enabled_for(None)


# ------------------------------------------------------------------ צד האתר
def start(kind, phone=None, email=None):
    """פותח בקשה וקושר אותה לדפדפן הנוכחי. מחזיר את הבקשה."""
    from flask import session
    from app import db
    from models import PortalVerify
    old = session.get('cust_pv') or {}
    if old.get('id'):
        prev = PortalVerify.query.get(old['id'])
        if prev and prev.status == 'pending':
            prev.status = 'expired'
    tok = secrets.token_urlsafe(24)
    now = datetime.utcnow()
    req = PortalVerify(kind=kind, phone=phone, email=(email or '').lower() or None, browser_hash=_h(tok),
                       status='pending', created_at=now, expires_at=now + timedelta(minutes=MINUTES))
    db.session.add(req)
    db.session.commit()
    session['cust_pv'] = {'id': req.id, 'tok': tok}
    return req


def mine():
    """הבקשה של הדפדפן הנוכחי (או None)."""
    from flask import session
    from models import PortalVerify
    st = session.get('cust_pv') or {}
    if not st.get('id'):
        return None
    req = PortalVerify.query.get(st['id'])
    if not req or not hmac.compare_digest(req.browser_hash, _h(st.get('tok'))):
        return None
    if req.status == 'pending' and req.expires_at < datetime.utcnow():
        req.status = 'expired'
    return req


def forget():
    from flask import session
    session.pop('cust_pv', None)


# ------------------------------------------------------------------ צד ה-IVR
def pending_for_phone(phone):
    """בקשה פתוחה שאפשר לאשר בשיחה מהמספר הזה (או None)."""
    from sqlalchemy import or_, and_
    from models import PortalVerify
    from services.customer_phones import find_customer_by_phone
    if not phone or not enabled_for(phone):
        return None
    owner = find_customer_by_phone(phone)
    email = (owner.email or '').strip().lower() if owner else ''
    cond = and_(PortalVerify.kind == 'phone', PortalVerify.phone == phone)
    if email:
        cond = or_(cond, and_(PortalVerify.kind == 'email', PortalVerify.email == email))
    return (PortalVerify.query.filter(cond, PortalVerify.status == 'pending',
                                      PortalVerify.expires_at > datetime.utcnow())
            .order_by(PortalVerify.id.desc()).first())


def confirm(phone, req_id, accept=True):
    """נקרא מה-IVR אחרי הקשה. מחזיר 'done' / 'rejected' / 'conflict' / 'not_found'."""
    from app import db
    from models import PortalVerify, Customer
    from services import customer_auth as CA
    from services.customer_phones import find_customer_by_phone, normalize_phone
    phone = normalize_phone(phone)
    req = PortalVerify.query.filter_by(id=req_id).with_for_update().first()
    if not req or req.status != 'pending' or req.expires_at < datetime.utcnow():
        db.session.rollback()
        return 'not_found'
    c = find_customer_by_phone(phone)
    if req.kind == 'phone':
        if req.phone != phone:
            db.session.rollback()
            return 'not_found'
        if not c:                                  # בפועל ה-IVR כבר יצר לקוח בתחילת השיחה
            c = Customer(phone=phone, balance=0.0)
            db.session.add(c)
            db.session.flush()
    elif not c or (c.email or '').strip().lower() != (req.email or ''):
        db.session.rollback()
        return 'not_found'
    req.done_at = datetime.utcnow()
    if not accept:
        req.status = 'rejected'
        db.session.commit()
        return 'rejected'
    if not CA.is_private_customer(c) or c.is_blocked:
        req.status = 'conflict'
        db.session.commit()
        log.info(f'portal verify {req.id}: customer {c.id} is not a private/active customer')
        return 'conflict'
    acc = CA.account_for(c)
    acc.phone_verified_at = datetime.utcnow()
    acc.enabled = True                              # נרשם בעצמו - גם במצב "רק מסומנים"
    req.status = 'done'
    req.customer_id = c.id
    db.session.commit()
    log.info(f'portal verify {req.id}: {req.kind} verified by call from {phone} -> customer {c.id}')
    return 'done'


# ------------------------------------------------------------------ חשבונות של מייל
def accounts_for_email(email, extra_ids=()):
    """כל החשבונות הפרטיים הפעילים של המייל (ושל חשבונות שקושרו ל-Google), עם מצב האימות."""
    from sqlalchemy import func, or_
    from models import Customer
    from services import customer_auth as CA
    from services.customer_phones import all_phones
    email = (email or '').strip().lower()
    conds = []
    if email:
        conds.append(func.lower(func.trim(Customer.email)) == email)
    if extra_ids:
        conds.append(Customer.id.in_(list(extra_ids)))
    if not conds:
        return []
    out = []
    for c in Customer.query.filter(or_(*conds)).order_by(Customer.id).limit(20).all():
        if not CA.is_private_customer(c) or c.is_blocked:
            continue
        phones = all_phones(c)
        acc = c.account
        # חשבון בלי שום טלפון - אין ממה לאמת בשיחה; המייל שכבר הוכח (קוד / Google) מספיק
        out.append({'c': c, 'phones': phones, 'masked': [mask_phone(p) for p in phones],
                    'verified': bool((acc and acc.phone_verified_at) or not phones), 'allowed': CA.portal_allowed(c)})
    return out
