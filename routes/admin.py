from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, send_file, make_response
from flask_login import login_user, logout_user, login_required, current_user
from werkzeug.security import check_password_hash
from app import db, login_manager
from models import Customer, Recording, Transaction, Settings, AdminUser, ManagerMessage, CustomerMessage, ConversationThread
from datetime import datetime, timedelta, timezone
from sqlalchemy import func
import io
import os
import re
import logging

import threading
log = logging.getLogger(__name__)

admin_bp = Blueprint('admin', __name__)

@admin_bp.app_template_global('get_fax_test_report')
def get_fax_test_report():
    try:
        return get_setting('fax_test_report', '')
    except Exception:
        return ''


@admin_bp.app_template_global('voice_templates')
def voice_templates():
    try:
        from services import voice_messages as VM
        return VM.templates()
    except Exception:
        return []


@admin_bp.app_template_global('get_fax_provider')
def get_fax_provider():
    try:
        return get_setting('fax_provider', 'exm') or 'exm'
    except Exception:
        return 'exm'


@admin_bp.context_processor
def inject_email_reg():
    """email_reg(כתובת) בתבניות - מצב המסירה של הכתובת במרשם (נטען פעם אחת לבקשה, רק כשמשתמשים בו)."""
    def email_reg(e):
        from flask import g
        from services import email_registry as ER
        e = ER.norm(e)
        if not e:
            return None
        if not hasattr(g, '_email_reg'):
            g._email_reg = {}
        if e not in g._email_reg:
            try:
                from models import EmailAddress, OutgoingEmail
                r = EmailAddress.query.filter_by(email=e).first()
                sent = db.session.query(OutgoingEmail.id).filter(func.lower(OutgoingEmail.to_email) == e,
                                                                 OutgoingEmail.status == 'sent').first() is not None
                g._email_reg[e] = {'status': r.status if r else 'unknown', 'delivered_count': r.delivered_count if r else 0,
                                   'reason_he': ER.reason_he(r.bounce_reason) if r and r.status == 'bounced' else '',
                                   'last_delivered_at': r.last_delivered_at if r else None,
                                   'bounce_reason': r.bounce_reason if r else '', 'last_event_at': r.last_event_at if r else None,
                                   'sent_before': sent}
            except Exception:
                db.session.rollback()
                g._email_reg[e] = None
        return g._email_reg[e]
    return {'email_reg': email_reg}


@admin_bp.context_processor
def inject_task_link_map():
    """task_link_map() בתבניות - איזו הודעה כבר צורפה למשימה פתוחה (נטען רק בעמודים שמשתמשים בו)."""
    def task_link_map():
        from flask import g
        if not hasattr(g, '_task_link_map'):
            try:
                from services import admin_tasks as AT
                g._task_link_map = AT.link_map()
            except Exception:
                db.session.rollback()
                g._task_link_map = {}
        return g._task_link_map
    return {'task_link_map': task_link_map}


@admin_bp.context_processor
def inject_new_messages_count():
    from models import ManagerMessage, CustomerMessage, GeneralInboxMessage
    try:
        from sqlalchemy import or_, and_, select
        # שלוש הספירות בשאילתה אחת (רצה בכל עמוד - כל פנייה למסד הנתונים עולה זמן)
        mm = select(func.count()).select_from(ManagerMessage).where(
            ManagerMessage.status == 'new',
            or_(
                and_(ManagerMessage.rec_url.isnot(None), ManagerMessage.rec_url != ''),
                ManagerMessage.source != 'ivr',
            )).scalar_subquery()
        cm = select(func.count(func.distinct(CustomerMessage.thread_id))).where(   # שיחות שממתינות לטיפול
            CustomerMessage.direction == 'in', CustomerMessage.is_read.is_(False)).scalar_subquery()
        gi = select(func.count()).select_from(GeneralInboxMessage).where(
            GeneralInboxMessage.is_read.is_(False)).scalar_subquery()
        from models import NedarimMessage
        nm = select(func.count()).select_from(NedarimMessage).where(
            NedarimMessage.is_read.is_(False)).scalar_subquery()
        from models import InstitutionChatMessage
        im = select(func.count(func.distinct(InstitutionChatMessage.institution_id))).where(
            InstitutionChatMessage.direction == 'in', InstitutionChatMessage.is_read.is_(False)).scalar_subquery()
        count = int(db.session.execute(select(mm + cm + gi + nm + im)).scalar() or 0)
    except Exception:
        count = 0
    try:   # שאילתה אחת לשתי ההגדרות שבכל עמוד
        vals = dict(db.session.query(Settings.key, Settings.value)
                    .filter(Settings.key.in_(['maintenance_mode', 'dial_url_template', 'deploy_last_status'])).all())
    except Exception:
        vals = {}
    return {'new_messages_count': count, 'maintenance_on': vals.get('maintenance_mode') == '1',
            'dial_tpl': (vals.get('dial_url_template') or '').strip() or 'tel:{phone}',
            'deploy_last_status': vals.get('deploy_last_status') or ''}

@login_manager.user_loader
def load_user(user_id):
    # מוסדות מתחברים דרך אותו Flask-Login, אבל עם קידומת 'inst-' ב-get_id
    # (ראה models.Institution.get_id) כדי להבדיל מהתחברות מנהל-על רגילה.
    if isinstance(user_id, str) and user_id.startswith('inst-'):
        from models import Institution
        return Institution.query.get(int(user_id.split('-', 1)[1]))
    if isinstance(user_id, str) and user_id.startswith('cust-'):
        from models import Customer
        try:
            return Customer.query.get(int(user_id.split('-', 1)[1]))
        except ValueError:
            return None
    return AdminUser.query.get(int(user_id))

def get_setting(key, default=''):
    s = Settings.query.filter_by(key=key).first()
    return s.value if s else default

def set_setting(key, value):
    s = Settings.query.filter_by(key=key).first()
    if s:
        s.value = value
        s.updated_at = datetime.utcnow()
    else:
        s = Settings(key=key, value=value)
        db.session.add(s)
    db.session.commit()

def _admin_credentials_from_env():
    """שם משתמש וסיסמה של מנהל-העל נקבעים אך ורק במשתני הסביבה (Railway):
    ADMIN_USERNAME (ברירת מחדל: admin) ו-ADMIN_PASSWORD. שום דבר מזה לא נשמר
    או נקרא מהגדרות הניהול / מסד הנתונים."""
    from services.security import admin_credentials
    return admin_credentials()


@admin_bp.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        import hmac, time
        from services import security as sec
        if sec.login_blocked():
            flash('יותר מדי ניסיונות כניסה שגויים - נסה שוב בעוד 15 דקות')
            return render_template('admin/login.html'), 429
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        env_user, env_pass = _admin_credentials_from_env()
        if not env_pass:
            log.error('admin login refused: ADMIN_PASSWORD environment variable is not set')
            flash('לא הוגדר משתנה הסביבה ADMIN_PASSWORD בשרת - יש להגדיר אותו ב-Railway')
            return render_template('admin/login.html')
        ok = (hmac.compare_digest(username.encode('utf-8'), env_user.encode('utf-8'))
              and hmac.compare_digest(password.encode('utf-8'), env_pass.encode('utf-8')))
        if ok:
            if sec.google_required():
                # שלב ב': אימות Google, רק מהכתובות שהוגדרו ב-ADMIN_GOOGLE_EMAILS.
                # עד שלב ב' המשתמש עוד לא מחובר - רק סימון זמני ש"הסיסמה עברה".
                if not (os.environ.get('GOOGLE_OAUTH_CLIENT_ID') and os.environ.get('GOOGLE_OAUTH_CLIENT_SECRET')):
                    log.error('admin login: ADMIN_GOOGLE_EMAILS is set but GOOGLE_OAUTH_CLIENT_ID/SECRET are missing')
                    flash('נדרש אימות Google אך Google OAuth לא הוגדר בשרת (GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET)')
                    return render_template('admin/login.html')
                from flask import session as flask_session
                flask_session.clear()
                flask_session['admin_pw_ok'] = time.time()
                return redirect(url_for('admin.google_start'))
            return _finish_admin_login(env_user)
        sec.register_failed_login()
        log.warning(f'admin login failed from {sec.client_ip()}')
        time.sleep(1)  # האטה קלה נגד ניחושים
        flash('שם משתמש או סיסמה שגויים')
    return render_template('admin/login.html')

def _finish_admin_login(env_user, google_email=None):
    """מסיים כניסה של מנהל אחרי שכל שלבי האימות עברו."""
    from flask import session as flask_session
    from services import security as sec
    # Flask-Login צריך אובייקט משתמש; השורה בטבלה משמשת רק כמזהה (ללא סיסמה)
    user = AdminUser.query.filter_by(username=env_user).first()
    if not user:
        user = AdminUser(username=env_user, password_hash='!env-only')
        db.session.add(user)
        db.session.commit()
    flask_session.clear()
    login_user(user)
    flask_session['admin_fp'] = sec.admin_session_fp()
    if google_email:
        flask_session['admin_google'] = google_email.lower()
    flask_session.permanent = True
    sec.clear_failed_logins()
    return redirect(url_for('admin.dashboard'))


GOOGLE_AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'
GOOGLE_USERINFO_URL = 'https://www.googleapis.com/oauth2/v3/userinfo'
PW_STEP_MAX_AGE = 600  # אחרי שהסיסמה עברה - 10 דקות להשלים את שלב Google


@admin_bp.route('/auth/google/start')
def google_start():
    import secrets, time, urllib.parse
    from flask import session as flask_session
    from services import security as sec
    if not sec.google_required():
        return redirect(url_for('admin.login'))
    if time.time() - float(flask_session.get('admin_pw_ok') or 0) > PW_STEP_MAX_AGE:
        flash('יש להתחיל את הכניסה מחדש עם שם משתמש וסיסמה')
        return redirect(url_for('admin.login'))
    client_id = os.environ.get('GOOGLE_OAUTH_CLIENT_ID')
    if not client_id:
        flash('Google OAuth לא הוגדר בשרת')
        return redirect(url_for('admin.login'))
    state = secrets.token_urlsafe(24)
    flask_session['admin_google_state'] = state
    params = {
        'client_id': client_id,
        'redirect_uri': url_for('admin.google_callback', _external=True),
        'response_type': 'code', 'scope': 'openid email', 'state': state,
        'prompt': 'select_account',
    }
    return redirect(f'{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}')


@admin_bp.route('/auth/google/callback')
def google_callback():
    import time, hmac
    import requests as req
    from flask import session as flask_session
    from services import security as sec
    if not sec.google_required():
        return redirect(url_for('admin.login'))
    if sec.login_blocked():
        flash('יותר מדי ניסיונות כניסה שגויים - נסה שוב בעוד 15 דקות')
        return render_template('admin/login.html'), 429
    expected_state = flask_session.pop('admin_google_state', None)
    pw_ok_at = float(flask_session.get('admin_pw_ok') or 0)
    got_state = request.args.get('state') or ''
    if (not expected_state or not hmac.compare_digest(got_state.encode(), expected_state.encode())
            or time.time() - pw_ok_at > PW_STEP_MAX_AGE):
        flask_session.clear()
        flash('אירעה שגיאת אימות, יש להתחיל את הכניסה מחדש')
        return redirect(url_for('admin.login'))
    code = request.args.get('code')
    if not code:
        flask_session.clear()
        flash('ההתחברות עם Google בוטלה')
        return redirect(url_for('admin.login'))
    try:
        token_res = req.post(GOOGLE_TOKEN_URL, data={
            'code': code,
            'client_id': os.environ.get('GOOGLE_OAUTH_CLIENT_ID'),
            'client_secret': os.environ.get('GOOGLE_OAUTH_CLIENT_SECRET'),
            'redirect_uri': url_for('admin.google_callback', _external=True),
            'grant_type': 'authorization_code',
        }, timeout=15)
        token_res.raise_for_status()
        access_token = token_res.json().get('access_token')
        info_res = req.get(GOOGLE_USERINFO_URL, headers={'Authorization': f'Bearer {access_token}'}, timeout=15)
        info_res.raise_for_status()
        info = info_res.json()
    except Exception:
        log.exception('admin google callback: token/userinfo exchange failed')
        flask_session.clear()
        flash('שגיאה באימות Google, נסה שוב')
        return redirect(url_for('admin.login'))
    email = (info.get('email') or '').strip().lower()
    verified = info.get('email_verified') in (True, 'true', 'True')
    if not (email and verified and email in sec.allowed_admin_emails()):
        sec.register_failed_login()
        log.warning(f'admin google login DENIED for {email!r} (verified={verified}) from {sec.client_ip()}')
        flask_session.clear()
        flash('חשבון Google זה אינו מורשה להיכנס לממשק הניהול')
        return redirect(url_for('admin.login'))
    env_user, _ = _admin_credentials_from_env()
    log.info(f'admin login OK via password + google ({email})')
    return _finish_admin_login(env_user, email)


@admin_bp.route('/logout')
@login_required
def logout():
    logout_user()
    from flask import session as flask_session
    flask_session.clear()
    return redirect(url_for('admin.login'))

# --- אפליקציה מותקנת (PWA): התקנה מכרום/אדג' כתוכנה, חלון נפרד, צפייה בלי חיבור ---
_PWA_ICONS = {}
_GH_ICONS = 'https://raw.githubusercontent.com/saryDavidovich/phone-transcription/main/static/pwa/'


def _pwa_icon_data(name):
    if name not in _PWA_ICONS:
        import base64
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static', 'pwa', name)
        with open(path, 'rb') as f:
            _PWA_ICONS[name] = 'data:image/png;base64,' + base64.b64encode(f.read()).decode('ascii')
    return _PWA_ICONS[name]


def _pwa_icon_svg():
    """הסמל כציור וקטורי (טקסט, לא תמונה) - static/pwa/icon.svg."""
    if 'svg' not in _PWA_ICONS:
        from urllib.parse import quote
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static', 'pwa', 'icon.svg')
        with open(path, encoding='utf-8') as f:
            _PWA_ICONS['svg'] = 'data:image/svg+xml,' + quote(f.read(), safe='')
    return _PWA_ICONS['svg']


@admin_bp.route('/manifest.webmanifest')
def pwa_manifest():
    """הגדרות התוכנה המותקנת. הסמל - ציור וקטורי בלבד (בלי תמונות PNG, שנטפרי מטשטשים).
    התחילית data: נכתבת עם תו מקודד ב-JSON (\\u003a) - לדפדפן זה בדיוק אותו דבר, אבל
    מסנן שסורק את הטקסט לא מזהה אותו כתמונה מוטמעת."""
    import json
    svg = _pwa_icon_svg()
    data = {
        'name': 'מערכת תמלול - ניהול', 'short_name': 'מערכת תמלול',
        'description': 'ממשק הניהול של מערכת התמלול',
        'lang': 'he', 'dir': 'rtl',
        'id': '/admin/', 'start_url': '/admin/dashboard', 'scope': '/admin/',
        'display': 'standalone', 'background_color': '#0f1117', 'theme_color': '#1a1d27',
        # הסמל נטען מכתובת של גיטהאב: נטפרי מאשרים תמונה לפי הכתובת שלה, ושם היא כבר
        # מאושרת (מהאתר שלנו - או מוטמעת - היא נחסמת ומטושטשת). הציור הווקטורי נשאר כגיבוי.
        'icons': [
            {'src': _GH_ICONS + 'icon-192.png', 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
            {'src': _GH_ICONS + 'icon-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
            {'src': _GH_ICONS + 'icon-maskable-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
            {'src': svg, 'sizes': 'any', 'type': 'image/svg+xml', 'purpose': 'any'},
        ],
    }
    body = json.dumps(data, ensure_ascii=False).replace('"data:', '"data\\u003a')
    resp = make_response(body)
    resp.mimetype = 'application/json'      # סוג נפוץ שנטפרי מעבירים (הדפדפן לא בודק את הסוג)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@admin_bp.route('/sw.js')
def pwa_service_worker():
    """מוגש מתוך /admin כדי שהתחום שלו יהיה כל עמודי הניהול (הקובץ עצמו: static/pwa/sw.js)."""
    from flask import send_from_directory
    resp = send_from_directory(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'static', 'pwa'),
                               'sw.js', mimetype='application/javascript', max_age=0)
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


_LIVE = {'at': 0.0, 'data': None, 'err': None}
_LIVE_LOCK = __import__('threading').Lock()


def _ivr_live_calls():
    """השיחות שעל הקו משרת ה-IVR - עם מטמון קצר (2.5 שניות) משותף לכל הבקשות בשרת.
    הדשבורד והעיגול בתפריט שואלים כל כמה שניות מכל לשונית פתוחה; בלי המטמון כל שאלה כזו
    תפסה תהליך שרת עד שה-IVR ענה, וזה האט את כל הממשק."""
    import time
    import requests
    ivr_url = os.environ.get('NODE_IVR_URL', '').rstrip('/')
    secret = os.environ.get('INTERNAL_PROXY_SECRET', '')
    if not (ivr_url and secret):
        return None, 'NODE_IVR_URL / INTERNAL_PROXY_SECRET לא מוגדרים'
    with _LIVE_LOCK:
        if time.time() - _LIVE['at'] < 2.5:
            return _LIVE['data'], _LIVE['err']
        try:
            r = requests.get(f'{ivr_url}/internal/live-calls', headers={'X-Internal-Secret': secret}, timeout=3)
            r.raise_for_status()
            _LIVE.update(data=r.json().get('calls', []), err=None)
        except Exception as e:
            _LIVE.update(data=None, err=f'שרת ה-IVR לא ענה ({type(e).__name__})')
        _LIVE['at'] = time.time()
        return _LIVE['data'], _LIVE['err']


@admin_bp.route('/live-calls')
@login_required
def live_calls():
    """לוח חי בדשבורד: השיחות שעל הקו עכשיו, משרת ה-IVR (/internal/live-calls).
    נקרא מהדפדפן כל כמה שניות - רק כשהדשבורד פתוח וגלוי."""
    raw, err = _ivr_live_calls()
    if raw is None:
        return jsonify({'ok': False, 'error': err})
    calls = [dict(c) for c in raw]
    # זיהוי כמו בכניסה לשיחה (find_customer_and_row) - גם מספר נוסף של לקוח ולא רק המספר הראשי
    from services.customer_phones import find_customer_and_row
    by_phone = {}
    for ph in {c.get('phone') for c in calls if c.get('phone')}:
        try:
            by_phone[ph] = find_customer_and_row(ph)[0]
        except Exception:
            db.session.rollback()
    for c in calls:
        cu = by_phone.get(c.get('phone'))
        c['name'] = (cu.name or '') if cu else ''
        c['customer_id'] = cu.id if cu else None
    return jsonify({'ok': True, 'calls': calls})


@admin_bp.route('/live-count')
@login_required
def live_count():
    """מספר השיחות החיות בלבד - לעיגול ליד "דשבורד" בתפריט הצד (כל 10 שניות)."""
    calls, _err = _ivr_live_calls()
    if calls is None:
        return jsonify({'ok': False})
    try:
        # גם מי בשיחה - בשביל כרטיס הלקוח ("בשיחה עכשיו"), מאותה בדיקה בלי פנייה נוספת
        return jsonify({'ok': True, 'count': len(calls),
                        'calls': [{'phone': c.get('phone', ''), 'stage': c.get('stage', ''),
                                   'seconds': c.get('seconds', 0)} for c in calls]})
    except Exception:
        return jsonify({'ok': False})


@admin_bp.route('/live-calls/action', methods=['POST'])
@login_required
def live_call_action():
    """העברת מתקשר מהלוח החי: לתפריט / לאפשרות בתפריט הראשי / לשלוחה בימות / ניתוק."""
    import requests
    ivr_url = os.environ.get('NODE_IVR_URL', '').rstrip('/')
    secret = os.environ.get('INTERNAL_PROXY_SECRET', '')
    if not (ivr_url and secret):
        return jsonify({'ok': False, 'error': 'NODE_IVR_URL / INTERNAL_PROXY_SECRET לא מוגדרים'})
    data = request.get_json(silent=True) or {}
    payload = {'id': str(data.get('id', '')), 'type': str(data.get('type', '')),
               'target': str(data.get('target', ''))[:40]}
    try:
        r = requests.post(f'{ivr_url}/internal/live-action', json=payload,
                          headers={'X-Internal-Secret': secret}, timeout=25)
        out = r.json()
    except Exception as e:
        return jsonify({'ok': False, 'error': f'שרת ה-IVR לא ענה ({type(e).__name__})'})
    logging.getLogger(__name__).info(f"live-call action by {getattr(current_user, 'username', '?')}: {payload} -> {out}")
    return jsonify(out)


@admin_bp.route('/')
@admin_bp.route('/dashboard')
@login_required
def dashboard():
    from datetime import timedelta
    today = datetime.utcnow().date()
    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = today.replace(day=1)
    one_month_ago = datetime.utcnow() - timedelta(days=30)
    one_year_ago = datetime.utcnow() - timedelta(days=365)

    # סטטיסטיקות כלליות
    stats = {
        'total_customers': Customer.query.filter(Customer.activated_at.isnot(None)).count(),
        'active_customers': Customer.query.filter_by(is_blocked=False).count(),
        'blocked_customers': Customer.query.filter_by(is_blocked=True).count(),
        'total_recordings': Recording.query.count(),
        'today_recordings': Recording.query.filter(
            Recording.created_at >= today_start
        ).count(),
        'month_revenue': db.session.query(func.sum(Transaction.amount)).filter(
            Transaction.type == 'charge',
            Transaction.created_at >= month_start
        ).scalar() or 0,
        'total_revenue': db.session.query(func.sum(Transaction.amount)).filter(
            Transaction.type == 'charge'
        ).scalar() or 0,
        'total_balance': db.session.query(func.sum(Customer.balance)).scalar() or 0,
        # לקוחות לא פעילים
    }
    # לקוחות לא פעילים = כל הלקוחות פחות מי שהקליט בתקופה (NOT IN על תת-שאילתה היה איטי מאוד)
    _active_since = lambda since: db.session.query(func.count(func.distinct(Recording.customer_id))).filter(
        Recording.created_at >= since, Recording.customer_id.isnot(None)).scalar() or 0
    stats['inactive_month'] = max(0, stats['total_customers'] - _active_since(one_month_ago))
    stats['inactive_year'] = max(0, stats['total_customers'] - _active_since(one_year_ago))

    # חיובי ארנקות היום — לפי סוג, ערוץ ושיטת שליחה: חישוב במסד הנתונים (קודם נטענו כל הקלטות היום לזיכרון)
    from sqlalchemy import case
    tier = func.coalesce(Recording.transcription_tier, 'gemini')
    is_email = func.coalesce(Recording.call_id, '').like('email-%')
    basic = ~tier.in_(('premium', 'video'))
    def _sum_if(cond):
        return func.coalesce(func.sum(case((cond, Recording.cost), else_=0)), 0)
    def _cnt_if(cond):
        return func.coalesce(func.sum(case((cond, 1), else_=0)), 0)
    row = db.session.query(
        func.count(Recording.id), func.coalesce(func.sum(Recording.cost), 0),
        _sum_if(basic), _sum_if(tier == 'premium'), _sum_if(tier == 'video'),
        _cnt_if(basic), _cnt_if(tier == 'premium'), _cnt_if(tier == 'video'),
        _sum_if(~is_email), _sum_if(is_email), _cnt_if(~is_email), _cnt_if(is_email),
        _cnt_if(Recording.delivery_method == 'email'), _cnt_if(Recording.delivery_method == 'fax'),
    ).filter(Recording.created_at >= today_start, Recording.status == 'delivered', Recording.cost > 0).one()

    # סטטיסטיקות OCR היום
    from models import OcrResult
    ocr_row = db.session.query(func.count(OcrResult.id), func.coalesce(func.sum(OcrResult.cost), 0),
                               func.coalesce(func.sum(OcrResult.char_count), 0)).filter(
        OcrResult.created_at >= today_start, OcrResult.status == 'completed').one()
    ocr_stats = {'count': ocr_row[0], 'total_cost': float(ocr_row[1] or 0), 'total_chars': int(ocr_row[2] or 0)}

    keys = ['count', 'total_cost', 'basic_cost', 'premium_cost', 'video_cost', 'basic_count', 'premium_count',
            'video_count', 'phone_cost', 'email_cost', 'phone_count', 'email_count', 'sent_email_count', 'sent_fax_count']
    billing_stats = {k: (float(v or 0) if k.endswith('_cost') else int(v or 0)) for k, v in zip(keys, row)}

    from sqlalchemy.orm import joinedload
    recent_recordings = Recording.query.options(*_light(Recording), joinedload(Recording.customer)) \
        .order_by(Recording.created_at.desc()).limit(10).all()
    recent_transactions = Transaction.query.options(joinedload(Transaction.customer)) \
        .order_by(Transaction.created_at.desc()).limit(10).all()

    pending_stats = {
        'recordings': Recording.query.filter_by(status='pending_payment').count(),
        'ocr': OcrResult.query.filter_by(status='pending_payment').count(),
    }
    pending_stats['total'] = pending_stats['recordings'] + pending_stats['ocr']

    return render_template('admin/dashboard.html',
        stats=stats,
        billing_stats=billing_stats,
        ocr_stats=ocr_stats,
        pending_stats=pending_stats,
        recent_recordings=recent_recordings,
        recent_transactions=recent_transactions
    )

@admin_bp.route('/customers')
@login_required
def customers():
    from sqlalchemy import case, or_

    search = request.args.get('q', '')
    page = request.args.get('page', 1, type=int)
    sort = request.args.get('sort', '')
    from services.customer_activity import activate_pending
    activate_pending()

    # תתי-שאילתות מצטברות (לא N+1) - מספר/סכום טעינות (charge) ומספר הקלטות, לכל לקוח
    load_sq = db.session.query(
        Transaction.customer_id.label('cid'),
        func.count(Transaction.id).label('load_count'),
        func.sum(Transaction.amount).label('load_total')
    ).filter(Transaction.type == 'charge').group_by(Transaction.customer_id).subquery()

    rec_sq = db.session.query(
        Recording.customer_id.label('cid'),
        func.count(Recording.id).label('rec_count')
    ).group_by(Recording.customer_id).subquery()

    load_count_col = func.coalesce(load_sq.c.load_count, 0)
    load_total_col = func.coalesce(load_sq.c.load_total, 0)
    rec_count_col = func.coalesce(rec_sq.c.rec_count, 0)
    has_contact_col = case(
        (or_(
            (Customer.email.isnot(None)) & (Customer.email != ''),
            (Customer.fax.isnot(None)) & (Customer.fax != '')
        ), 1),
        else_=0
    )

    query = Customer.query \
        .outerjoin(load_sq, Customer.id == load_sq.c.cid) \
        .outerjoin(rec_sq, Customer.id == rec_sq.c.cid) \
        .add_columns(load_count_col, load_total_col, rec_count_col)
    if sort == 'potential':
        # מיון לפי פוטנציאל (services/customer_potential.py) - רק כשבוחרים במיון הזה
        from services import customer_potential as CP
        _p = CP.subqueries(db)
        for _sq in _p:
            query = query.outerjoin(_sq, Customer.id == _sq.c.cid)
        potential_col = CP.score_expr(*_p)

    # רק לקוחות שעשו פעולה כלשהי; מי שרק התקשר - בלשונית "מתקשרים" (services/customer_activity.py).
    # בחיפוש - גם מתקשרים (מסומנים), כדי שחיפוש מספר תמיד ימצא אותו
    if not search:
        query = query.filter(Customer.activated_at.isnot(None))
    if search:
        from models import CustomerPhone
        _extra_ids = db.session.query(CustomerPhone.customer_id).filter(
            CustomerPhone.phone.contains(search) | CustomerPhone.email.contains(search))
        query = query.filter(
            Customer.phone.contains(search) |
            Customer.name.contains(search) |
            Customer.email.contains(search) |
            Customer.id.in_(_extra_ids)
        )

    sort_map = {
        'contact': [has_contact_col.desc(), Customer.created_at.desc()],
        'ever_loaded': [(load_count_col > 0).desc(), load_total_col.desc()],
        'balance': [Customer.balance.desc()],
        'most_used': [rec_count_col.desc()],
        'load_count': [load_count_col.desc()],
    }
    if sort == 'potential':
        sort_map['potential'] = [potential_col.desc(), Customer.created_at.desc()]
    query = query.order_by(*sort_map.get(sort, [Customer.created_at.desc()]))

    paginated = query.paginate(page=page, per_page=50)

    # חיפוש מהסרגל הצדדי (go=1): תוצאה אחת בלבד - נכנסים ישר לכרטיס הלקוח
    if search and request.args.get('go') and paginated.total == 1:
        return redirect(url_for('admin.customer_detail', id=paginated.items[0][0].id))

    customers_list = [row[0] for row in paginated.items]
    recording_counts = {row[0].id: row[3] for row in paginated.items}
    load_counts = {row[0].id: row[1] for row in paginated.items}
    load_totals = {row[0].id: float(row[2]) for row in paginated.items}

    from services import customer_potential as _CPOT
    return render_template('admin/customers.html', potential=_CPOT.describe(customers_list),
        dash_ago=__import__('services.customer_dashboard', fromlist=['x']).ago,
        customers=paginated, customers_list=customers_list, search=search,
        recording_counts=recording_counts, load_counts=load_counts, load_totals=load_totals,
        current_sort=sort, callers_count=Customer.query.filter(Customer.activated_at.is_(None)).count())

@admin_bp.route('/customers/add', methods=['GET', 'POST'])
@login_required
def add_customer():
    if request.method == 'POST':
        phone = request.form.get('phone', '').strip()
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip()
        fax = request.form.get('fax', '').strip()
        balance = float(request.form.get('balance', 0) or 0)
        delivery_method = request.form.get('delivery_method', 'email')

        if not phone:
            flash('מספר טלפון הוא שדה חובה')
            return render_template('admin/add_customer.html')

        from services.customer_phones import find_customer_by_phone
        existing = find_customer_by_phone(phone)
        if existing:
            flash('לקוח עם מספר טלפון זה כבר קיים')
            return render_template('admin/add_customer.html')

        customer = Customer(
            phone=phone,
            name=name,
            email=email,
            fax=fax,
            balance=balance,
            delivery_method=delivery_method,
            activated_at=datetime.utcnow(),      # נוסף ידנית - לקוח
        )
        db.session.add(customer)
        db.session.commit()
        from services.welcome_email import welcome_if_new
        welcome_if_new(None, email, name, phone, balance)

        if balance > 0:
            txn = Transaction(
                customer_id=customer.id,
                amount=balance,
                type='credit',
                description='יתרה ראשונית'
            )
            db.session.add(txn)
            db.session.commit()

        flash(f'לקוח {phone} נוסף בהצלחה')
        return redirect(url_for('admin.customer_detail', id=customer.id))

    return render_template('admin/add_customer.html')

@admin_bp.route('/customers/export/excel')
@login_required
def export_customers_excel():
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'לקוחות'

    headers = ['ID', 'טלפון', 'שם', 'מייל', 'פקס', 'יתרה', 'שיטת משלוח', 'חסום', 'תאריך הצטרפות']
    ws.append(headers)

    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill(start_color='2563EB', end_color='2563EB', fill_type='solid')
        cell.alignment = Alignment(horizontal='center')

    customers = Customer.query.order_by(Customer.created_at.desc()).all()
    for c in customers:
        ws.append([
            c.id,
            c.phone,
            c.name or '',
            c.email or '',
            c.fax or '',
            round(c.balance, 2),
            c.delivery_method or '',
            'כן' if c.is_blocked else 'לא',
            c.created_at.strftime('%d/%m/%Y %H:%M') if c.created_at else ''
        ])

    for col in ws.columns:
        max_length = max(len(str(cell.value or '')) for cell in col)
        ws.column_dimensions[col[0].column_letter].width = max(max_length + 2, 12)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'customers_{datetime.now().strftime("%Y%m%d")}.xlsx'
    )

def _light(model, keep=()):
    """אפשרויות שאילתה שלא טוענות עמודות כבדות (קבצים, JSON, טקסט ארוך) - לעמודי רשימה.
    העמודה נטענת רק אם ניגשים אליה בפועל (שאילתה קטנה נוספת), כך ששום דבר לא נשבר."""
    from sqlalchemy.orm import defer
    from sqlalchemy import LargeBinary, Text, JSON
    opts = []
    for col in model.__table__.columns:
        if col.key in keep:
            continue
        if isinstance(col.type, (LargeBinary, Text, JSON)) or col.type.__class__.__name__ in ('JSONB',):
            opts.append(defer(getattr(model, col.key)))
    return opts


def _excel_templates_for(customer):
    """תבניות אקסל של הלקוח לתצוגה בכרטיס (שלוחה 1 ← 3)."""
    try:
        from models import ExcelTemplate
        from services.excel_tables import template_columns, template_rows
        out = []
        for t in ExcelTemplate.query.filter_by(customer_id=customer.id).order_by(ExcelTemplate.id).all():
            out.append({'id': t.id, 'name': t.name or '(השם עוד לא תומלל)', 'columns': template_columns(t),
                        'rows': len(template_rows(t)), 'updated': t.rows_updated_at or t.updated_at})
        return out
    except Exception as e:
        logging.getLogger(__name__).error(f'excel templates for customer {customer.id}: {e}')
        return []


@admin_bp.route('/customers/<int:id>/cost-report')
@login_required
def customer_cost_report(id):
    """הורדת דוח עלויות (Excel) - ?from=YYYY-MM-DD&to=YYYY-MM-DD, ריק = מההתחלה / עד היום."""
    from services import cost_report as CR
    customer = Customer.query.get_or_404(id)
    f, t = request.args.get('from') or None, request.args.get('to') or None
    data, _totals = CR.build_xlsx(customer, CR.load_transactions(id, f, t), f, t)
    return send_file(io.BytesIO(data), as_attachment=True, download_name=CR.filename(customer),
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def _billing_info(customer):
    from services import pricing as P
    kinds = ('basic', 'premium', 'video', 'excel')
    return {'unit': P.unit_minutes(customer), 'label': P.plan_label(customer),
            'p20': {k: P.price_20(k) for k in kinds}, 'p5': {k: P.price_5(k) for k in kinds},
            'names': P.KIND_NAMES, 'fax': P.fax_surcharge(type('C', (), {'billing_unit': 5})(), 60, 'fax')}


def _customer_defaults(customer):
    """ברירת המחדל להקלטה (שלוחה 4) - נשמרת לפעמים כטקסט JSON ולפעמים כאובייקט."""
    import json
    ds = customer.default_settings
    if isinstance(ds, str):
        try:
            ds = json.loads(ds)
        except ValueError:
            ds = {}
    ds = ds if isinstance(ds, dict) else {}
    return {'tier': 'premium' if ds.get('tier') == 'premium' else 'gemini',
            'language': ds.get('language') if ds.get('language') in ('he', 'yi', 'en') else 'he',
            'output_language': ds.get('output_language') or 'he',
            'summary': bool(ds.get('summary')),
            'is_set': bool(ds)}


@admin_bp.route('/customers/<int:id>/billing-unit', methods=['POST'])
@login_required
def customer_billing_unit(id):
    """מחירון ללקוח: חיוב לפי 20 דקות (ברירת מחדל) או לפי 5 דקות."""
    customer = Customer.query.get_or_404(id)
    customer.billing_unit = 5 if request.form.get('billing_unit') == '5' else 20   # 20 במפורש - גובר גם על מוסד שמוגדר ל-5
    db.session.commit()
    flash('✔ המחירון של הלקוח עודכן: ' + ('חיוב לפי 5 דקות' if customer.billing_unit == 5 else 'חיוב לפי 20 דקות (רגיל)'))
    return redirect(url_for('admin.customer_detail', id=id) + '#billing')


@admin_bp.route('/customers/<int:id>/defaults', methods=['POST'])
@login_required
def customer_defaults_save(id):
    """עריכת ברירת המחדל להקלטה מהממשק - אותם ערכים בדיוק כמו בשלוחה 4 בטלפון."""
    customer = Customer.query.get_or_404(id)
    tier = 'premium' if request.form.get('tier') == 'premium' else 'gemini'
    if tier == 'premium':
        new = {'tier': 'premium', 'output_language': 'original' if request.form.get('output_language') == 'original' else 'he'}
        old = _customer_defaults(customer)
        new['language'] = old['language']
    else:
        lang = request.form.get('language') if request.form.get('language') in ('he', 'yi', 'en') else 'he'
        out = request.form.get('output_language')
        out = out if (lang != 'he' and out in (lang, 'he')) else ('he' if lang == 'he' else lang)
        new = {'tier': 'gemini', 'language': lang, 'output_language': out}
    new['summary'] = request.form.get('summary') == '1'
    customer.default_settings = new
    db.session.commit()
    flash('✔ ברירת המחדל להקלטה עודכנה')
    return redirect(url_for('admin.customer_detail', id=id) + '#defaults')


def _voice_messages_for(customer_id):
    """הודעות קוליות לתצוגה בממשק (customer_id=None - תפוצתיות), עם מי שמע."""
    from models import VoiceMessage, VoiceMessageHeard
    q = VoiceMessage.query.options(*_light(VoiceMessage, keep=('text',)))
    q = q.filter(VoiceMessage.customer_id == customer_id) if customer_id else q.filter(VoiceMessage.customer_id.is_(None))
    msgs = q.order_by(VoiceMessage.created_at.desc()).limit(50).all()
    out = []
    for m in msgs:
        heard = VoiceMessageHeard.query.filter_by(message_id=m.id)
        first = heard.order_by(VoiceMessageHeard.heard_at).first() if customer_id else None
        out.append({'m': m,
                    'heard_count': heard.filter(VoiceMessageHeard.listened_at.isnot(None)).count(),
                    'announced_count': heard.filter(VoiceMessageHeard.announced > 0).count(),
                    'listened_at': first.listened_at if first else None,
                    'announced': (first.announced or 0) if first else 0})
    return out


@admin_bp.route('/voice-messages/create', methods=['POST'])
@login_required
def voice_message_create():
    from services import voice_messages as VM
    cid = request.form.get('customer_id', '')
    customer_id = int(cid) if cid.isdigit() else None
    back = (url_for('admin.customer_detail', id=customer_id) + '#voice' if customer_id
            else url_for('admin.broadcast_message') + '#voice')
    source = request.form.get('source')
    text = (request.form.get('text') or '').strip()
    audio, filename = None, ''
    if source in ('upload', 'record'):
        f = request.files.get('audio_record' if source == 'record' else 'audio_file')
        if f and f.filename:
            audio, filename = f.read(), f.filename
    try:
        if source == 'narrator':      # הנוסח בקול הקריין (הקול היציב) - נשמר כקובץ שמע
            from services import narrator as N
            if not text:
                raise ValueError('יש לכתוב את נוסח ההודעה')
            raw, _engine = N.synthesize(text)
            audio, _secs = N.prepare(raw)
            filename = 'narrator.wav'
        elif source == 'template':    # הקלטה מתבנית שמורה
            from models import VoiceTemplate
            tpl = VoiceTemplate.query.get(int(request.form.get('template_id') or 0))
            if not tpl or not tpl.file_data:
                raise ValueError('התבנית לא נמצאה')
            audio, filename, text = tpl.file_data, 'template.wav', (tpl.text or '')
        m = VM.create(customer_id, 'tts' if source == 'tts' else 'file',
                      text=text, audio=audio, filename=filename,
                      repeat_times=request.form.get('repeat_times') or 1)
        if request.form.get('save_template') == '1' and source != 'template':
            hint = ''
            if source in ('upload', 'record') and not text:
                from zoneinfo import ZoneInfo as _ZI
                when = datetime.now(_ZI('Asia/Jerusalem')).strftime('%d/%m %H:%M')
                hint = (f'קובץ {filename.rsplit(".", 1)[0]}' if source == 'upload' and filename else 'הקלטה מהממשק') + f' ({when})'
            VM.save_template(text, m.file_data if m.kind == 'file' else None, hint)
        flash(f'✔ ההודעה הקולית #{m.id} נשמרה - ' +
              ('הלקוח ישמע אותה בכניסה הבאה למערכת' if customer_id else 'כל הלקוחות ישמעו אותה בכניסה הבאה למערכת'))
        if request.form.get('tzintuk') == '1':   # צינתוק - דרך מודול הצינתוקים החינמי בלבד
            if customer_id:
                ok, msg = VM.tzintuk_customer(Customer.query.get(customer_id))
                flash(('📳 ' if ok else '⚠ ') + msg)
            else:
                n = VM.tzintuk_everyone_async()
                flash(f'📳 הצינתוק נשלח ברקע ל-{n} רשימות (הכללית והאישיות)')
    except Exception as e:
        flash(f'⚠ ההודעה לא נשמרה: {e}')
    return redirect(back)


@admin_bp.route('/voice-messages/preview', methods=['POST'])
@login_required
def voice_message_preview():
    """השמעת ניסיון בקול הקריין, לפני השמירה (שמע מוטמע בדף - נטפרי חוסמים שמע מהאתר)."""
    from services import narrator as N
    text = (request.form.get('text') or '').strip()
    if not text:
        return jsonify({'ok': False, 'error': 'יש לכתוב את נוסח ההודעה'})
    try:
        raw, _engine = N.synthesize(text)
        wav, secs = N.prepare(raw)
        return jsonify({'ok': True, 'mp3': N.preview_mp3_b64(wav), 'secs': secs})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)[:300]})


@admin_bp.route('/voice-messages/template-delete', methods=['POST'])
@login_required
def voice_template_delete():
    from services import voice_messages as VM
    VM.delete_template(request.form.get('id') or 0)
    return jsonify({'ok': True})


@admin_bp.route('/voice-messages/template/<int:tid>/preview')
@login_required
def voice_template_preview(tid):
    """השמעה של תבנית הקלטה בממשק (שמע מוטמע בדף - נטפרי חוסמים שמע מהאתר)."""
    from models import VoiceTemplate
    from services import narrator as N
    t = VoiceTemplate.query.get_or_404(tid)
    if not t.file_data:
        return jsonify({'ok': False, 'error': 'זו תבנית טקסט'})
    return jsonify({'ok': True, 'mp3': N.preview_mp3_b64(t.file_data)})


@admin_bp.route('/voice-messages/<int:mid>/toggle', methods=['POST'])
@login_required
def voice_message_toggle(mid):
    from models import VoiceMessage
    m = VoiceMessage.query.get_or_404(mid)
    m.active = not m.active
    db.session.commit()
    flash('ההודעה ' + ('הופעלה' if m.active else 'הושבתה - לא תושמע יותר'))
    return redirect((url_for('admin.customer_detail', id=m.customer_id) if m.customer_id else url_for('admin.broadcast_message')) + '#voice')


@admin_bp.route('/voice-messages/<int:mid>/delete', methods=['POST'])
@login_required
def voice_message_delete(mid):
    from models import VoiceMessage, VoiceMessageHeard
    m = VoiceMessage.query.get_or_404(mid)
    back = (url_for('admin.customer_detail', id=m.customer_id) if m.customer_id else url_for('admin.broadcast_message')) + '#voice'
    VoiceMessageHeard.query.filter_by(message_id=m.id).delete()
    db.session.delete(m)
    db.session.commit()
    flash('ההודעה הקולית נמחקה')
    return redirect(back)


@admin_bp.route('/voice-messages/<int:mid>/listen')
@login_required
def voice_message_listen(mid):
    """השמעה בממשק: מימות (נטפרי חוסמת שמע מהאתר שלנו), עם המפתח המוגבל להורדה בלבד."""
    from models import VoiceMessage
    from routes.recording_proxy import _YEMOT_DOWNLOAD_API_KEY
    m = VoiceMessage.query.get_or_404(mid)
    if m.yemot_path and _YEMOT_DOWNLOAD_API_KEY:
        from urllib.parse import quote
        return redirect('https://www.call2all.co.il/ym/api/DownloadFile?token='
                        f'{quote(_YEMOT_DOWNLOAD_API_KEY, safe="")}&path={quote("ivr2:" + m.yemot_path, safe="")}')
    if not m.file_data:
        return 'אין קובץ שמע', 404
    from routes.download_utils import plain_audio_response
    return plain_audio_response(m.file_data, 'audio/wav', f'הודעה_{m.id}.wav', 'message.wav')


@admin_bp.route('/customers/<int:id>/cost-report/email', methods=['POST'])
@login_required
def customer_cost_report_email(id):
    from services import cost_report as CR
    customer = Customer.query.get_or_404(id)
    to = (request.form.get('to_email') or customer.email or '').strip()
    if not to or '@' not in to:
        flash('אין ללקוח כתובת מייל - הדוח לא נשלח')
        return redirect(url_for('admin.customer_detail', id=id) + '#cost-report')
    f, t = request.form.get('from') or None, request.form.get('to') or None
    txns = CR.load_transactions(id, f, t)
    data, totals = CR.build_xlsx(customer, txns, f, t)
    try:
        CR.send_email(to, customer, data, totals, CR.period_label(txns, f, t))
        flash(f'דוח העלויות נשלח ל-{to}')
    except Exception as e:
        logging.getLogger(__name__).error(f'cost report email failed (customer {id}): {e}')
        flash(f'שליחת הדוח נכשלה: {e}')
    return redirect(url_for('admin.customer_detail', id=id) + '#cost-report')


@admin_bp.route('/customers/<int:id>/excel/<int:tid>')
@login_required
def customer_excel_download(id, tid):
    """הורדת הטבלה המצטברת הנוכחית של תבנית (כמו שהלקוח יקבל בהקלטה הבאה ב"המשך")."""
    from models import ExcelTemplate
    from services import excel_tables as X
    t = ExcelTemplate.query.get_or_404(tid)
    if t.customer_id != id:
        return 'not found', 404
    data = X.build_xlsx(t.name or 'טבלה', X.template_columns(t), X.template_rows(t))
    return send_file(io.BytesIO(data), as_attachment=True, download_name=f'{X.safe_filename(t.name)}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@admin_bp.route('/customers/<int:id>')
@login_required
def customer_detail(id):
    from models import OcrResult, ConversationThread, ManuscriptPage, ProofingRound, Institution
    customer = Customer.query.get_or_404(id)
    try:   # סטטוס הצינתוקים מימות (נשמר דקה בזיכרון)
        from services import voice_messages as _VM
        _VM.sync_tzintuk()
    except Exception as e:
        db.session.rollback()
        import logging; logging.getLogger(__name__).warning(f'tzintuk sync: {e}')
    # בלי עמודות כבדות (קבצים/תמלולים/JSON) - העמוד מציג רק נתוני רשימה
    # לקוח עם אלפי הקלטות/עסקאות - מציגים את האחרונות בלבד (מהירות), עם "הצג הכל"
    show_all = request.args.get('all') == '1'
    # טעינה מדורגת: בכניסה רגילה העמוד עולה בלי החלקים הכבדים (רק כותרות ומספרים), והדפדפן מביא
    # אותם מיד אחר כך ברקע (?full=1) ומשלים אותם במקום (ראו lazy-ph בתבנית)
    lite = request.args.get('full') != '1' and not show_all
    # טעינה לפי לשונית (?full=1&tab=writing): רק החלקים הכבדים של הלשונית הזו
    TAB_SECS = {'recordings': {'recordings'}, 'writing': {'ocr', 'dictation', 'proofing'},
                'money': {'money'}, 'comm': {'threads'}}
    ALL_SECS = set().union(*TAB_SECS.values())
    want_tab = request.args.get('tab')
    loaded = set() if lite else (TAB_SECS.get(want_tab, set()) if want_tab and not show_all else ALL_SECS)
    LIST_LIMIT = None if show_all else 150
    rec_q = Recording.query.options(*_light(Recording)).filter_by(customer_id=id).order_by(Recording.created_at.desc())
    txn_q = Transaction.query.filter_by(customer_id=id).order_by(Transaction.created_at.desc())
    recordings = (rec_q.limit(LIST_LIMIT).all() if LIST_LIMIT else rec_q.all()) if 'recordings' in loaded else []
    transactions = (txn_q.limit(LIST_LIMIT).all() if LIST_LIMIT else txn_q.all()) if 'money' in loaded else []
    recordings_total = Recording.query.filter_by(customer_id=id).count() if (not recordings or (LIST_LIMIT and len(recordings) >= LIST_LIMIT)) else len(recordings)
    transactions_total = Transaction.query.filter_by(customer_id=id).count() if (not transactions or (LIST_LIMIT and len(transactions) >= LIST_LIMIT)) else len(transactions)
    ocr_results = [] if 'ocr' not in loaded else OcrResult.query.options(*_light(OcrResult)).filter_by(customer_id=id).order_by(OcrResult.created_at.desc()).all()
    manuscript_pages = [] if 'dictation' not in loaded else ManuscriptPage.query.options(*_light(ManuscriptPage)).filter_by(customer_id=id).order_by(ManuscriptPage.created_at.desc()).all()
    # כל סבבי ההגהה ששייכים לכל כתבי-היד של הלקוח הזה (יכול להיות כמה סבבים
    # על אותו כתב-יד - ראה models.ProofingRound) - כל שורה מסמנת בבירור
    # לאיזה הקראה מקורית היא שייכת (r.manuscript_page), כדי להבדיל בפרופיל
    # הלקוח בין עלות ההקראה הראשונית לבין עלות ההגהה.
    proofing_rounds = [] if 'proofing' not in loaded else (ProofingRound.query.options(*_light(ProofingRound)).join(ManuscriptPage)
                        .filter(ManuscriptPage.customer_id == id)
                        .order_by(ProofingRound.requested_at.desc()).all())
    threads = ConversationThread.query.filter_by(customer_id=id).order_by(ConversationThread.created_at.desc()).all()
    mt = _mail_and_tasks_for(customer)
    calls_q = _customer_calls_query(customer)
    # לשונית "סקירה" - רק בטעינה הראשית (לא בטעינה ברקע של החלקים הכבדים)
    dash = None
    if not request.headers.get('X-Lazy'):
        try:
            from services import customer_dashboard as CDB
            dash = CDB.build(customer, calls_q, mt.get('admin_msgs'), mt.get('my_tasks'), mt.get('new_replies_count') or 0)
        except Exception:
            db.session.rollback()
            import logging; logging.getLogger(__name__).exception('customer dashboard')
    from services.customer_dashboard import ago as _ago
    # הודעות נכנסות נשארות "חדשות" עד לחיצה על "טופל" (עם הסבר) - צפייה בעמוד לא מנקה אותן
    return render_template('admin/customer_detail.html', dash=dash, dash_ago=_ago,
        customer=customer, recordings=recordings, transactions=transactions,
        ocr_results=ocr_results, manuscript_pages=manuscript_pages, proofing_rounds=proofing_rounds,
        threads=threads, timedelta=timedelta, lite=lite, promo_line=_promo_line(customer),
        excel_templates=_excel_templates_for(customer),
        cust_defaults=_customer_defaults(customer),
        billing=_billing_info(customer), portal=_portal_info(customer),
        voice_messages=_voice_messages_for(customer.id),
        recordings_total=recordings_total, transactions_total=transactions_total,
        calls_total=calls_q.count(),
        loaded=loaded,
        msg_attachments={} if 'threads' not in loaded else _attachments_for('customer_message_id', [m.id for t in threads for m in t.messages]),
        all_institutions=Institution.query.order_by(Institution.name).all(),
        ad_info=_ad_info(customer),
        **mt)


@admin_bp.route('/customers/<int:id>/note', methods=['POST'])
@login_required
def customer_note(id):
    """הערה פנימית בכרטיס הלקוח (שמירה אוטומטית מהסקירה)."""
    customer = Customer.query.get_or_404(id)
    customer.admin_note = str((request.get_json(silent=True) or {}).get('note') or '')[:5000]
    db.session.commit()
    return jsonify({'ok': True})


def _promo_line(customer):
    from services import pricing as P
    st = P.promo_settings()
    if not st['on']:
        return '(המבצע כבוי כרגע - מפעילים בהגדרות)'
    if not P.promo_active(customer):
        if customer.institution_id:
            return '(תלמיד מוסד - המבצע לא חל)'
        if st['until'] and P._il_now().strftime('%Y-%m-%d') > st['until']:
            return '(המבצע הסתיים)'
        if st['needs_balance'] and (customer.balance or 0) < P.unit_price(customer, 'basic') and (st['scope'] == 'all' or customer.promo_free):
            return '(המבצע רק למי שיש לו יתרה בארנק - ללקוח אין יתרה)'
        return '(המבצע כרגע רק ללקוחות מסומנים)'
    left = P.promo_seconds_left(customer)
    txt = (f'פעיל ללקוח: ההקלטה הבאה היום חינם עד {left // 60} דקות' if left
           else 'פעיל ללקוח: ההקלטה החינמית של היום כבר נוצלה')
    return txt + (' (המבצע לכל הלקוחות)' if st['scope'] == 'all' else '')


def _customer_admin_messages(customer):
    """כל ההודעות למנהל שהגיעו מהלקוח (מכל הטלפונים שלו): הודעות טלפון/מערכת ונדרים פלוס - לכרטיס הלקוח."""
    from models import NedarimMessage, CustomerPhone
    from sqlalchemy import or_, and_
    phones = {customer.phone} if customer.phone else set()
    phones |= {p.phone for p in CustomerPhone.query.filter_by(customer_id=customer.id).all() if p.phone}
    if not phones:
        return []
    out = []
    for m in (ManagerMessage.query.filter(ManagerMessage.phone.in_(list(phones)),
                                          or_(and_(ManagerMessage.rec_url.isnot(None), ManagerMessage.rec_url != ''),
                                              ManagerMessage.source != 'ivr'))
              .order_by(ManagerMessage.created_at.desc()).limit(100).all()):
        out.append({'kind': 'phone', 'id': m.id, 'at': m.created_at, 'source': m.source or '', 'phone': m.phone,
                    'text': m.transcript or '', 'note': m.admin_note or '', 'status': m.status,
                    'new': m.status == 'new', 'open': m.status != 'done', 'has_audio': bool(m.rec_url)})
    tails = {re.sub(r'\D', '', p)[-9:] for p in phones if len(re.sub(r'\D', '', p)) >= 9}
    if tails:
        for m in (NedarimMessage.query.filter(or_(*[NedarimMessage.client_phone.ilike(f'%{t[-7:]}%') for t in tails]))
                  .order_by(NedarimMessage.created_at.desc()).limit(50).all()):
            if re.sub(r'\D', '', m.client_phone or '')[-9:] not in tails:
                continue
            out.append({'kind': 'nedarim', 'id': m.id, 'at': m.created_at, 'source': 'nedarim', 'phone': m.client_phone,
                        'text': m.message or ('הודעה קולית' if m.record_file else ''), 'note': m.handled_note or '',
                        'status': 'done' if m.is_read else 'new', 'new': not m.is_read, 'open': not m.is_read,
                        'has_audio': False})
    out.sort(key=lambda r: r['at'] or datetime.min, reverse=True)
    return out


def _mail_and_tasks_for(customer):
    """לכרטיס הלקוח: אנשי קשר, מיילים ששלח מהטלפון (עם התגובות), ומשימות."""
    from models import CustomerContact, OutgoingEmail, EmailReply, CustomerTask
    from services import tasks as TK
    outs = OutgoingEmail.query.filter_by(customer_id=customer.id).order_by(OutgoingEmail.created_at.desc()).limit(30).all()
    replies = {}
    if outs:
        for r in (EmailReply.query.filter(EmailReply.outgoing_id.in_([o.id for o in outs]))
                  .order_by(EmailReply.created_at.asc()).all()):
            replies.setdefault(r.outgoing_id, []).append(r)
    # שרשורים בתצוגת צ'אט: כל ההודעות (של הלקוח ושל הנמען) לפי סדר הזמן, שרשור אחרון למעלה
    threads = {}
    for o in sorted(outs, key=lambda x: x.created_at):
        key = o.thread_ref or o.ref
        th = threads.setdefault(key, {'ref': key, 'name': o.to_name, 'email': o.to_email, 'items': [], 'last': o.created_at})
        th['items'].append({'dir': 'out', 'at': o.created_at, 'body': o.transcript or '', 'status': o.status,
                            'error': o.error, 'cost': o.cost or 0, 'reply': bool(o.in_reply_to_id),
                            'recording_id': o.recording_id})
        for r in replies.get(o.id, []):
            th['items'].append({'dir': 'in', 'at': r.created_at, 'body': r.body or '', 'from': r.from_email,
                                'heard': bool(r.heard_at)})
    for th in threads.values():
        th['items'].sort(key=lambda i: i['at'])
        th['last'] = th['items'][-1]['at']
        th['new'] = sum(1 for i in th['items'] if i['dir'] == 'in' and not i['heard'])
    mail_threads = sorted(threads.values(), key=lambda t: t['last'], reverse=True)
    tasks = (CustomerTask.query.filter(CustomerTask.customer_id == customer.id, CustomerTask.status != 'draft')
             .order_by(CustomerTask.created_at.desc()).limit(30).all())
    return {'admin_msgs': _customer_admin_messages(customer),
            'contacts': CustomerContact.query.filter_by(customer_id=customer.id).order_by(CustomerContact.id).all(),
            'outgoing_emails': outs, 'email_replies': replies, 'customer_tasks': tasks, 'mail_threads': mail_threads,
            'task_when': lambda t: TK.when_text(t.due_at, t.recurrence) if t.due_at else '—',
            'task_channels': TK.channels_he,
            'new_replies_count': EmailReply.query.filter_by(customer_id=customer.id, heard_at=None).count(),
            **_admin_tasks_for(customer)}


def _admin_tasks_for(customer):
    """לכרטיס הלקוח: המשימות שלי (המנהל) שקשורות ללקוח - "לחזור אליו"."""
    from models import AdminTask
    from services import admin_tasks as AT
    rows = (AdminTask.query.filter(AdminTask.customer_id == customer.id, AdminTask.status != 'cancelled')
            .order_by(AdminTask.status.desc(), AdminTask.created_at.desc()).limit(20).all())
    now_local = datetime.now(AT._tz())
    return {'my_tasks': rows, 'my_tasks_open': sum(1 for t in rows if t.status == 'open'),
            'at_local': AT.to_local, 'at_interval': AT.interval_label, 'at_intervals': AT.INTERVALS,
            'at_now': datetime.utcnow(),
            'at_default_dt': (now_local + timedelta(days=1)).strftime('%Y-%m-%dT10:00')}


@admin_bp.route('/customers/<int:id>/contacts/add', methods=['POST'])
@login_required
def customer_contact_add(id):
    from services import customer_mail as CM
    customer = Customer.query.get_or_404(id)
    c, err = CM.add_contact(customer, request.form.get('email'), request.form.get('name', ''))
    flash('איש הקשר נשמר' if c else f'לא נשמר: {err}')
    return redirect(url_for('admin.customer_detail', id=id) + '#sec-mail')


@admin_bp.route('/customers/<int:id>/contacts/<int:cid>/delete', methods=['POST'])
@login_required
def customer_contact_delete(id, cid):
    from services import customer_mail as CM
    CM.delete_contact(Customer.query.get_or_404(id), cid)
    flash('איש הקשר נמחק')
    return redirect(url_for('admin.customer_detail', id=id) + '#sec-mail')


@admin_bp.route('/customers/<int:id>/contacts/send-link', methods=['POST'])
@login_required
def customer_contacts_send_link(id):
    from services import customer_mail as CM
    customer = Customer.query.get_or_404(id)
    if not customer.email:
        flash('ללקוח אין כתובת מייל')
    else:
        CM.send_contacts_summary(customer, customer.email)
        flash(f'נשלח ל-{customer.email} מייל עם רשימת אנשי הקשר והסבר איך מעדכנים אותם במייל')
    return redirect(url_for('admin.customer_detail', id=id) + '#sec-mail')


@admin_bp.route('/customers/<int:id>/tasks/<int:tid>/cancel', methods=['POST'])
@login_required
def customer_task_cancel(id, tid):
    from services import tasks as TK
    flash('המשימה בוטלה' if TK.cancel(Customer.query.get_or_404(id), tid) else 'המשימה לא נמצאה')
    return redirect(url_for('admin.customer_detail', id=id) + '#sec-tasks')

@admin_bp.route('/customers/<int:id>/link-institution', methods=['POST'])
@login_required
def force_link_institution(id):
    """מנהל-העל הופך לקוח לתלמיד של מוסד - מיד, בלי בקשת אישור ללקוח."""
    from models import Institution
    from services.student_links import admin_force_link
    customer = Customer.query.get_or_404(id)
    inst = Institution.query.get(request.form.get('institution_id', type=int) or 0)
    ok, msg = admin_force_link(inst, customer, request.form.get('display_name'))
    flash(('✅ ' if ok else '⚠️ ') + msg)
    return redirect(url_for('admin.customer_detail', id=id))

@admin_bp.route('/customers/<int:id>/block', methods=['POST'])
@login_required
def block_customer(id):
    customer = Customer.query.get_or_404(id)
    customer.is_blocked = not customer.is_blocked
    db.session.commit()
    status = 'נחסם' if customer.is_blocked else 'בוטל חסם'
    flash(f'לקוח {status} בהצלחה')
    return redirect(url_for('admin.customer_detail', id=id))

@admin_bp.route('/customers/<int:id>/delete', methods=['POST'])
@login_required
def delete_customer(id):
    from services.customer_delete import delete_customer as _purge_customer
    customer = Customer.query.get_or_404(id)
    phone = customer.phone
    _purge_customer(customer)
    db.session.commit()
    flash(f'לקוח {phone} נמחק בהצלחה')
    return redirect(url_for('admin.customers'))

@admin_bp.route('/customers/<int:id>/yemot-recording', methods=['GET', 'POST'])
@login_required
def customer_yemot_recording(id):
    """הוספת הקלטה מתיקיית ההקלטות בימות ללקוח ותמלולה - להקלטה שלא הגיעה לאתר
    (למשל לקוח שניתק לפני שבחר יעד, לפני התיקון של 08.12.2026). נשלחת ליעד של הלקוח, אם יש."""
    import uuid
    from services import yemot_calls_import as Y
    from services.customer_phones import effective_contact
    from services.transcribe import transcribe_async
    customer = Customer.query.get_or_404(id)
    folder = '/recordings'
    if request.method == 'POST':
        name = (request.form.get('file') or '').strip()
        if not re.fullmatch(r'[\w\-]{1,40}\.(wav|mp3)', name):
            flash('⚠ שם קובץ לא תקין')
            return redirect(url_for('admin.customer_yemot_recording', id=id))
        path = f'{folder}/{name}'
        rec_url = f'https://www.call2all.co.il/ym/api/DownloadFile?token={Y.token()}&path=ivr2:{path}'
        em, fx, method = effective_contact(customer, customer.phone)
        to = (fx if method == 'fax' else em) or em or fx or ''
        method = ('fax' if to and to == fx else 'email') if to else 'none'
        call_id = f'ym-{name.rsplit(".", 1)[0]}-{uuid.uuid4().hex[:6]}'
        rec = Recording(call_id=call_id, customer_id=customer.id, duration_seconds=0, status='processing',
                        delivery_method=method, delivered_to=to, rec_url=rec_url,
                        transcription_tier='basic', language='he', output_language='he')
        db.session.add(rec)
        db.session.commit()
        transcribe_async(call_id, rec_url, customer.id, method, to, 0, 'basic', 'he', 'he')
        flash(f'✔ {name} נוסף ללקוח ונשלח לתמלול' + (f' - התמלול יישלח ל-{to}' if to else ' (אין ללקוח מייל/פקס - יישמר בכרטיס בלבד)'))
        return redirect(url_for('admin.customer_detail', id=id))
    dirs, files, err = Y.list_dir(folder)
    def num(f):
        m = re.match(r'(\d+)', f['name'])
        return int(m.group(1)) if m else -1
    files = sorted([f for f in files if re.search(r'\.(wav|mp3)$', f['name'], re.I)], key=num, reverse=True)
    total = len(files)
    q = (request.args.get('q') or '').strip()
    show_all = request.args.get('all') == '1'
    if q:
        files = [f for f in files if _yemot_file_match(f, q)]
    elif not show_all:
        files = files[:60]
    return render_template('admin/yemot_recording.html', customer=customer, files=files, err=err, folder=folder,
                           q=q, show_all=show_all, total=total)


def _yemot_file_date(s):
    from datetime import datetime as _dt
    s = str(s or '').strip()
    if s.isdigit() and len(s) >= 9:
        try:
            return _dt.fromtimestamp(int(s))
        except Exception:
            return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%d/%m/%Y %H:%M:%S', '%d/%m/%Y %H:%M', '%Y-%m-%d', '%d/%m/%Y'):
        try:
            return _dt.strptime(s[:len(_dt.now().strftime(fmt))], fmt)
        except Exception:
            pass
    return None


def _yemot_file_match(f, q):
    """חיפוש קובץ בתיקיית ההקלטות: לפי שם (1948) או לפי תאריך (08/12, 8.12.2026)."""
    if q.lower() in f['name'].lower() or q in str(f.get('date') or ''):
        return True
    m = re.fullmatch(r'(\d{1,2})[./\-](\d{1,2})(?:[./\-](\d{2,4}))?', q)
    if not m:
        return False
    d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
    dt = _yemot_file_date(f.get('date'))
    if dt is None:
        return False
    return dt.day == d and dt.month == mo and (not y or dt.year % 100 == int(y) % 100)


@admin_bp.route('/yemot-file/<name>')
@login_required
def yemot_file_play(name):
    """השמעת קובץ מתיקיית ההקלטות בימות (הפניה ישירה לימות, כמו בהורדת הקלטות - נטפרי חוסם שמע מהאתר)."""
    from services import yemot_calls_import as Y
    if not re.fullmatch(r'[\w\-]{1,40}\.(wav|mp3)', name):
        from flask import abort
        abort(404)
    return redirect(f'https://www.call2all.co.il/ym/api/DownloadFile?token={Y.token()}&path=ivr2:/recordings/{name}')


@admin_bp.route('/customers/<int:id>/credit', methods=['POST'])
@login_required
def credit_customer(id):
    customer = Customer.query.get_or_404(id)
    amount = float(request.form.get('amount', 0))
    reason = request.form.get('reason', 'זיכוי ידני')
    if amount > 0:
        customer.balance = round(customer.balance + amount, 2)
        txn = Transaction(
            customer_id=id,
            amount=amount,
            type='credit',
            description=reason
        )
        db.session.add(txn)
        db.session.commit()
        try:
            from routes.dictate import trigger_pending_manuscripts
            trigger_pending_manuscripts(customer_id=id)
        except Exception:
            pass
        flash(f'לקוח זוכה ב-{amount:.2f} ₪')
    return redirect(url_for('admin.customer_detail', id=id))

@admin_bp.route('/customers/<int:id>/charge', methods=['POST'])
@login_required
def charge_customer(id):
    customer = Customer.query.get_or_404(id)
    amount = float(request.form.get('amount', 0))
    reason = request.form.get('reason', 'חיוב ידני')
    if amount > 0:
        customer.balance = round(customer.balance - amount, 2)
        txn = Transaction(
            customer_id=id,
            amount=-amount,
            type='debit',
            description=reason
        )
        db.session.add(txn)
        db.session.commit()
        flash(f'לקוח חויב ב-{amount:.2f} ₪')
    return redirect(url_for('admin.customer_detail', id=id))

@admin_bp.route('/customers/<int:id>/update', methods=['POST'])
@login_required
def update_customer(id):
    customer = Customer.query.get_or_404(id)
    old_email = customer.email
    customer.name = request.form.get('name', customer.name)
    customer.email = request.form.get('email', customer.email)
    customer.fax = request.form.get('fax', customer.fax)
    customer.delivery_method = request.form.get('delivery_method', customer.delivery_method)
    db.session.commit()
    from services.welcome_email import welcome_if_new
    sent = welcome_if_new(old_email, customer.email, customer.name, customer.phone, customer.balance)
    flash('פרטי לקוח עודכנו' + (' - נשלח מייל "ברוכים הבאים" לכתובת החדשה' if sent else ''))
    return redirect(url_for('admin.customer_detail', id=id))

# ---------------------------------------------------------------------
# מספרי טלפון נוספים על לקוח אחד (חשבון חיוב משותף - למשל בעל ואשה)
# ---------------------------------------------------------------------
@admin_bp.route('/customers/<int:id>/phones/add', methods=['POST'])
@login_required
def add_customer_phone(id):
    from services.customer_phones import add_phone
    customer = Customer.query.get_or_404(id)
    ok, msg = add_phone(customer, request.form.get('phone', ''), request.form.get('label'),
                        request.form.get('email'), request.form.get('fax'))
    if ok:
        from services.welcome_email import welcome_if_new
        from services.customer_phones import normalize_phone
        if welcome_if_new(None, request.form.get('email'), customer.name,
                          normalize_phone(request.form.get('phone', '')), customer.balance):
            msg += ' - נשלח מייל "ברוכים הבאים"'
    flash(msg)
    return redirect(url_for('admin.customer_detail', id=id) + '#extra-phones')


@admin_bp.route('/customers/<int:id>/phones/<int:phone_id>/update', methods=['POST'])
@login_required
def update_customer_phone(id, phone_id):
    from models import CustomerPhone
    row = CustomerPhone.query.filter_by(id=phone_id, customer_id=id).first_or_404()
    old_email = row.email
    row.label = (request.form.get('label') or '').strip() or None
    row.email = (request.form.get('email') or '').strip() or None
    row.fax = (request.form.get('fax') or '').strip() or None
    dm = request.form.get('delivery_method') or ''
    row.delivery_method = dm if dm in ('email', 'fax') else None
    db.session.commit()
    from services.welcome_email import welcome_if_new
    sent = welcome_if_new(old_email, row.email, row.customer.name if row.customer else None, row.phone,
                          row.customer.balance if row.customer else 0)
    flash('פרטי המספר עודכנו' + (' - נשלח מייל "ברוכים הבאים" לכתובת החדשה' if sent else ''))
    return redirect(url_for('admin.customer_detail', id=id) + '#extra-phones')


@admin_bp.route('/customers/<int:id>/phones/<int:phone_id>/delete', methods=['POST'])
@login_required
def delete_customer_phone(id, phone_id):
    from models import CustomerPhone
    row = CustomerPhone.query.filter_by(id=phone_id, customer_id=id).first_or_404()
    phone = row.phone
    db.session.delete(row)
    db.session.commit()
    flash(f'המספר {phone} הוסר מהלקוח')
    return redirect(url_for('admin.customer_detail', id=id) + '#extra-phones')


@admin_bp.route('/customers/<int:id>/phones/mode', methods=['POST'])
@login_required
def set_customer_phones_mode(id):
    customer = Customer.query.get_or_404(id)
    customer.phones_separate = request.form.get('separate') == '1'
    db.session.commit()
    flash('מצב המשלוח עודכן: ' + ('מייל/פקס נפרד לכל מספר' if customer.phones_separate else 'כל התמלולים למייל/פקס של הלקוח'))
    return redirect(url_for('admin.customer_detail', id=id) + '#extra-phones')


@admin_bp.route('/customers/<int:id>/send-recordings', methods=['POST'])
@login_required
def send_recordings(id):
    import os
    from services.transcribe import _send_email, _send_fax
    customer = Customer.query.get_or_404(id)
    recording_ids = request.form.getlist('recording_ids')
    send_method = request.form.get('send_method', 'email')
    send_to = request.form.get('send_to', '').strip()

    if not recording_ids:
        flash('לא נבחרו הקלטות')
        return redirect(url_for('admin.customer_detail', id=id))

    if not send_to:
        flash('יש להזין כתובת מייל או מספר פקס')
        return redirect(url_for('admin.customer_detail', id=id))

    sent = 0
    for rec_id in recording_ids:
        rec = Recording.query.get(int(rec_id))
        if not rec or not rec.transcript:
            continue
        try:
            from routes.recording_proxy import recording_download_url
            rec_url = recording_download_url(rec.id)
            if rec.transcription_tier == 'excel' and rec.excel_file:
                # טבלת אקסל - שולחים את הטבלה עצמה (מייל: קובץ אקסל, פקס: הטבלה כ-PDF), לא תמלול
                from services import excel_tables as X
                title = _excel_template_name(rec) or 'טבלה'
                if send_method == 'email':
                    X.send_excel_email(send_to, customer, title, rec.excel_file, 0, 0, (rec.duration_seconds or 0) // 60)
                else:
                    res = X.send_excel_fax(send_to, rec.excel_file, f'table_resend_{rec.id}.pdf')
                    if not res.get('ok'):
                        raise RuntimeError(res.get('error') or 'שליחת הפקס נכשלה')
            elif send_method == 'email':
                from services import ai_summary as AS
                _send_email(send_to, AS.delivery_transcript(rec, rec.transcript, rec.summary), customer, rec_url, rec.duration_seconds, source_filename=rec.source_filename, is_premium=(rec.transcription_tier == 'premium'),
                            summary=rec.summary or None)
            else:
                from services import ai_summary as AS
                _send_fax(send_to, AS.plain_for_fax(rec.summary) + AS.delivery_transcript(rec, rec.transcript or '', rec.summary), customer, rec.duration_seconds)
            sent += 1
        except Exception as e:
            flash(f'שגיאה בשליחת הקלטה {rec_id}: {e}')

    flash(f'נשלחו {sent} הקלטות בהצלחה')
    return redirect(url_for('admin.customer_detail', id=id))

@admin_bp.route('/customers/<int:id>/send-message', methods=['POST'])
@login_required
def send_customer_message(id):
    """שליחת הודעה ללקוח במייל, מתוך חשבונו בממשק הניהול. אם נשלח thread_id -
    ממשיכים שיחה קיימת (שרשור אמיתי, In-Reply-To/References). אם לא (או
    thread_id='new') - נפתחת שיחה חדשה ונפרדת, שתוצג בממשק בנפרד מהשיחות
    האחרות. השמירה ב-DB מיידית (מהירה); שליחת המייל בפועל רצה ברקע."""
    import threading, uuid as _uuid
    from models import CustomerMessage, ConversationThread
    customer = Customer.query.get_or_404(id)
    body = (request.form.get('body') or '').strip()
    thread_id = request.form.get('thread_id') or ''

    if not body:
        flash('יש להזין תוכן להודעה')
        return redirect(url_for('admin.customer_detail', id=id))

    if not (customer.email or '').strip():
        flash('ללקוח אין כתובת מייל רשומה')
        return redirect(url_for('admin.customer_detail', id=id))

    if thread_id and thread_id != 'new':
        thread = ConversationThread.query.filter_by(id=int(thread_id), customer_id=id).first()
        if not thread:
            flash('השיחה לא נמצאה')
            return redirect(url_for('admin.customer_detail', id=id))
    else:
        thread = ConversationThread(customer_id=id)
        db.session.add(thread)
        db.session.flush()  # כדי לקבל thread.id לפני commit

    # שרשור אמיתי בתוך אותה שיחה: מוצאים את ה-Message-ID של ההודעה היוצאת
    # האחרונה בשיחה הזו (אם יש), כדי לצרף In-Reply-To/References.
    prev_out = CustomerMessage.query.filter_by(thread_id=thread.id, direction='out') \
        .filter(CustomerMessage.message_id.isnot(None)) \
        .order_by(CustomerMessage.created_at.desc()).first()
    domain = (os.environ.get('SENDGRID_FROM_EMAIL', 'noreply@tamlulphone.co.il')).split('@')[-1]
    new_message_id = f"<conv-{thread.id}-{_uuid.uuid4().hex}@{domain}>"

    msg = CustomerMessage(thread_id=thread.id, customer_id=id, direction='out', body=body,
                           is_read=True, message_id=new_message_id)
    db.session.add(msg)
    db.session.commit()

    in_reply_to = prev_out.message_id if prev_out else None
    threading.Thread(
        target=_send_customer_conversation_email,
        args=(customer.email, customer.phone, body, new_message_id, in_reply_to),
        daemon=True,
    ).start()

    flash('ההודעה נשלחת...')
    return redirect(url_for('admin.customer_detail', id=id))


@admin_bp.route('/customers/<int:id>/threads/<int:thread_id>/delete', methods=['POST'])
@login_required
def delete_conversation_thread(id, thread_id):
    from models import ConversationThread, CustomerMessage
    thread = ConversationThread.query.filter_by(id=thread_id, customer_id=id).first_or_404()
    from models import MessageAttachment
    ids = [m.id for m in CustomerMessage.query.filter_by(thread_id=thread.id).all()]
    if ids:
        MessageAttachment.query.filter(MessageAttachment.customer_message_id.in_(ids)).delete(synchronize_session=False)
    CustomerMessage.query.filter_by(thread_id=thread.id).delete()
    db.session.delete(thread)
    db.session.commit()
    flash('השיחה נמחקה')
    return redirect(url_for('admin.customer_detail', id=id))


def _service_message_html(body, phone=None):
    """הודעת שירות לקוחות (שיחה עם לקוח / תיבת פניות) - באותו עיצוב של כל המיילים.
    body נכנס כמו שהוא (כמו קודם), כולל ירידות שורה."""
    from services import email_layout as L
    from services import email_templates as ET
    return ET.mail('service_message', {'טלפון': phone or ''}, {'הודעה': L.text_block(body, escape_text=False)},
                   phone=phone, can_reply=True)[1]


def _send_customer_conversation_email(to_email, phone, body, message_id, in_reply_to=None):
    """שולח מייל שיחה ללקוח (מהמנהל). רץ ברקע (thread נפרד) כדי לא לעכב את
    התגובה למנהל. Reply-To מוגדר לכתובת הקליטה הכללית של המערכת. Message-ID
    עצמאי + In-Reply-To/References - כדי שתוכנות מייל ישרשרו נכון בתוך אותה
    שיחה, במקום להציג כל הודעה כמייל נפרד."""
    from routes.email_inbound import TRANSCRIBE_INBOUND_EMAIL, CONVERSATION_MARKER
    try:
        import sendgrid
        from sendgrid.helpers.mail import Mail, Email, ReplyTo, Header

        html = _service_message_html(body, phone=phone)

        sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
        message = Mail(
            from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
            to_emails=to_email,
            subject=f'{CONVERSATION_MARKER} {phone}',
            html_content=html,
        )
        message.reply_to = ReplyTo(TRANSCRIBE_INBOUND_EMAIL, 'תמלול פון')
        message.header = Header('Message-ID', message_id)
        if in_reply_to:
            message.header = Header('In-Reply-To', in_reply_to)
            message.header = Header('References', in_reply_to)
        sg.send(message)
    except Exception as e:
        log.error(f"send_customer_conversation_email failed (to={to_email}): {e}")


@admin_bp.route('/customers/<int:id>/send-instructions', methods=['POST'])
@login_required
def admin_send_instructions(id):
    """כפתור ידני בממשק הניהול - שולח ללקוח את אותו מייל הוראות ששלוחה 5-1
    בטלפון שולחת (הוראות לשליחת קבצים לתמלול במייל)."""
    from routes.email_inbound import _send_instructions_email
    customer = Customer.query.get_or_404(id)
    if not (customer.email or '').strip():
        flash('ללקוח אין כתובת מייל רשומה')
        return redirect(url_for('admin.customer_detail', id=id))
    _send_instructions_email(customer.email, customer.phone, customer.name)
    flash('נשלחו הוראות לשליחת קבצים במייל')
    return redirect(url_for('admin.customer_detail', id=id))


@admin_bp.route('/customers/<int:id>/send-handwriting-instructions', methods=['POST'])
@login_required
def admin_send_handwriting_instructions(id):
    """כפתור ידני בממשק הניהול - שולח ללקוח את אותו מייל הוראות ששלוחה 6-1
    בטלפון שולחת (הוראות לשליחת כתב יד לזיהוי OCR)."""
    from routes.email_inbound import _send_handwriting_instructions_email
    customer = Customer.query.get_or_404(id)
    if not (customer.email or '').strip():
        flash('ללקוח אין כתובת מייל רשומה')
        return redirect(url_for('admin.customer_detail', id=id))
    _send_handwriting_instructions_email(customer.email, customer.phone, customer.name)
    flash('נשלחו הוראות לשליחת כתב יד במייל')
    return redirect(url_for('admin.customer_detail', id=id))

@admin_bp.route('/recordings')
@login_required
def recordings():
    page = request.args.get('page', 1, type=int)
    from sqlalchemy.orm import joinedload
    recordings = Recording.query.options(*_light(Recording), joinedload(Recording.customer)) \
        .order_by(Recording.created_at.desc()).paginate(page=page, per_page=50)
    return render_template('admin/recordings.html', recordings=recordings, timedelta=timedelta)

@admin_bp.route('/recordings/bulk-delete', methods=['POST'])
@login_required
def bulk_delete_recordings():
    recording_ids = request.form.getlist('recording_ids')
    if not recording_ids:
        flash('לא נבחרו הקלטות')
    else:
        ids = [int(x) for x in recording_ids if str(x).isdigit()]
        # שורות חיוב/זיכוי של ההקלטה נשארות בהיסטוריה הכספית של הלקוח - רק מנותקות מההקלטה
        # (אחרת המחיקה נחסמת: transactions.recording_id מצביע על ההקלטה)
        Transaction.query.filter(Transaction.recording_id.in_(ids)).update(
            {Transaction.recording_id: None}, synchronize_session=False)
        count = Recording.query.filter(Recording.id.in_(ids)).delete(synchronize_session=False)
        db.session.commit()
        flash(f'{count} הקלטות נמחקו בהצלחה')
    next_url = request.form.get('next') or url_for('admin.recordings')
    return redirect(next_url)

def _recording_prior_net_charge(rec):
    """כמה כסף נגבה בפועל מהלקוח על ההקלטה הזו (חיובים פחות זיכויים שקשורים
    אליה). 0 אם לא נגבה כלום או שכבר זוכה."""
    total = db.session.query(func.coalesce(func.sum(Transaction.amount), 0)).filter(
        Transaction.recording_id == rec.id).scalar() or 0
    return round(-float(total), 2) if total < 0 else 0.0


@admin_bp.route('/recordings/<int:id>')
@login_required
def recording_detail(id):
    import math
    recording = Recording.query.get_or_404(id)
    customer = recording.customer
    from services import pricing as P
    secs = recording.duration_seconds or 0
    units = P.units_for(customer, secs)
    return render_template(
        'admin/recording_detail.html', recording=recording,
        rt_units=units, rt_unit_minutes=P.unit_minutes(customer),
        rt_cost_basic=P.cost_for(customer, secs, 'basic'),
        rt_cost_premium=P.cost_for(customer, secs, 'premium'),
        rt_cost_summary=P.cost_for(customer, secs, 'summary') if customer else 0.0,
        ai_summary_on=__import__('services.ai_summary', fromlist=['x']).enabled_for(customer),
        rt_balance=float(customer.balance or 0) if customer else 0.0,
        rt_prior_charge=_recording_prior_net_charge(recording),
        rt_in_progress=recording.status in ('recording', 'processing', 'transcribing', 'alefbot_pending', 'queued'),
        excel_template_name=_excel_template_name(recording),
    )


def _excel_template_name(recording):
    if recording.transcription_tier != 'excel' or not recording.excel_template_id:
        return None
    from models import ExcelTemplate
    t = ExcelTemplate.query.get(recording.excel_template_id)
    return (t.name or 'ללא שם') if t else '(התבנית נמחקה)'


@admin_bp.route('/recordings/<int:id>/excel')
@login_required
def recording_excel_download(id):
    from services.excel_tables import safe_filename
    rec = Recording.query.get_or_404(id)
    if not rec.excel_file:
        return 'אין טבלה להקלטה הזו', 404
    return send_file(io.BytesIO(rec.excel_file), as_attachment=True,
                     download_name=f'{safe_filename(_excel_template_name(rec) or "טבלה")}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def _recording_source_available(rec):
    """בודק שקובץ האודיו של ההקלטה עדיין זמין לפני שליחה חוזרת לתמלול.
    מחזיר (True, '') או (False, הסבר)."""
    import requests as _rq
    url = (rec.rec_url or '').strip()
    if not url:
        return False, 'אין כתובת קובץ שמורה להקלטה הזו - אי אפשר לשלוח אותה שוב לתמלול'
    if '/api/recordings-email/' in url:
        # הקלטה שהגיעה במייל - נשמרת בדיסק המקומי של השרת (נמחק בדפלוי)
        from routes.email_inbound import RECORDINGS_EMAIL_DIR
        filename = url.rsplit('/', 1)[-1]
        path = os.path.join(RECORDINGS_EMAIL_DIR, filename)
        if os.path.exists(path):
            return True, ''
        if rec.file_data:
            try:
                os.makedirs(RECORDINGS_EMAIL_DIR, exist_ok=True)
                with open(path, 'wb') as f:
                    f.write(rec.file_data)
                return True, ''
            except OSError as e:
                return False, f'שחזור הקובץ נכשל: {e}'
        return False, 'קובץ האודיו של ההקלטה הזו (שהגיעה במייל) כבר לא נמצא בשרת - כנראה נמחק בעדכון מערכת. יש לבקש מהלקוח לשלוח אותו שוב'
    try:
        r = _rq.get(url, timeout=20, stream=True, headers={
            'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                           '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36')})
        ok = r.status_code < 400
        r.close()
        if not ok:
            return False, f'קובץ האודיו לא זמין כרגע (שגיאה {r.status_code})'
        return True, ''
    except Exception as e:
        return False, f'לא ניתן להגיע לקובץ האודיו: {e}'


@admin_bp.route('/recordings/<int:id>/retranscribe', methods=['POST'])
@login_required
def retranscribe_recording(id):
    """שולח הקלטה שוב לתמלול (רגיל=ג'מיני / מקצועי=אלף-בוט) - חיוב ושליחה ללקוח
    בדיוק כמו תמלול רגיל. אם כבר נגבה כסף על ההקלטה, אפשר לסמן זיכוי של החיוב
    הקודם כדי שהלקוח לא ישלם פעמיים."""
    rec = Recording.query.get_or_404(id)
    back = redirect(url_for('admin.recording_detail', id=id))
    tier = {'regular': 'gemini', 'professional': 'premium'}.get(request.form.get('tier', ''))
    if not tier:
        flash('יש לבחור סוג תמלול: רגיל או מקצועי')
        return back
    ok, msg = do_retranscribe(rec, tier, refund=request.form.get('refund') == '1')
    flash(msg if ok else '⚠ ' + msg)
    return back


def do_retranscribe(rec, tier, refund=False):
    """הלוגיקה של "תמלול מחדש" - משותפת לכפתור בממשק ולפקודות מנדרים פלוס.
    tier: 'gemini' (רגיל) / 'premium' (מקצועי). מחזיר (הצליח?, הודעה)."""
    from services.transcribe import transcribe_async
    customer = rec.customer
    if not customer:
        return False, 'לא נמצא לקוח משויך להקלטה'

    method = rec.delivery_method
    target = (rec.delivered_to or '').strip()
    if not target:
        if (customer.email or '').strip():
            method, target = 'email', customer.email.strip()
        else:
            return False, 'אין כתובת מייל/פקס למסירה ללקוח הזה - אי אפשר לשלוח את התמלול בסיום'
    if method not in ('email', 'fax'):
        method = 'email' if '@' in target else 'fax'

    ok, why = _recording_source_available(rec)
    if not ok:
        return False, why

    prior = _recording_prior_net_charge(rec)
    if prior > 0 and refund:
        customer.balance = (customer.balance or 0) + prior
        db.session.add(Transaction(
            customer_id=customer.id, amount=prior, type='credit', recording_id=rec.id,
            description=f'זיכוי על חיוב קודם - תמלול חוזר (הקלטה #{rec.id})'))

    rec.transcription_tier = tier
    rec.delivery_method = method
    rec.delivered_to = target
    rec.transcript = None
    rec.summary = None
    rec.alefbot_job_id = None
    rec.expires_at = None
    rec.cost = 0.0
    maintenance_on = get_setting('maintenance_mode', '0') == '1'
    rec.status = 'queued_maintenance' if maintenance_on else 'queued'
    db.session.commit()

    kind = 'מקצועי' if tier == 'premium' else 'רגיל'
    if maintenance_on:
        return True, f'מצב תחזוקה דלוק - ההקלטה תיכנס לתמלול ({kind}) כשיכבה'
    transcribe_async(
        call_id=rec.call_id, rec_url=rec.rec_url, customer_id=customer.id,
        delivery_method=method, delivered_to=target,
        duration_seconds=rec.duration_seconds or 0, transcription_tier=tier,
        language=rec.language or 'he', output_language=rec.output_language or 'he',
    )
    return True, f'✔ ההקלטה נשלחה שוב לתמלול {kind} - תחויב ותישלח ללקוח בסיום ({target})'

_YEMOT_PATH_RE = __import__('re').compile(r'^[\w\-/.]+$')


def _normalize_yemot_path(raw):
    """'1507' / '1507.wav' / 'recordings/1507' / '/recordings/1507.wav' / 'ivr2:/recordings/1507.wav'
    -> '/recordings/1507.wav'. מספר בלבד = תיקיית ההקלטות הרגילה. None אם לא תקין."""
    p = (raw or '').strip().replace('\\', '/')
    if p.lower().startswith('ivr2:'):
        p = p[5:]
    if not p or '..' in p or not _YEMOT_PATH_RE.match(p):
        return None
    if '/' not in p.strip('/'):
        p = 'recordings/' + p.strip('/')
    p = '/' + p.strip('/')
    if not p.lower().endswith('.wav'):
        p += '.wav'
    return p


def _yemot_probe(url):
    """בודק שהקובץ קיים בימות ומחזיר (True, שניות_משוערות) או (False, הסבר)."""
    import requests as _rq
    import struct
    try:
        with _rq.get(url, timeout=25, stream=True, headers={
                'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                               '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36')}) as r:
            if r.status_code >= 400:
                return False, f'ימות החזירו שגיאה {r.status_code}'
            head = next(r.iter_content(chunk_size=4096), b'')
            size = int(r.headers.get('Content-Length') or 0)
    except Exception as e:
        return False, f'לא ניתן להתחבר לימות: {e}'
    if not head.startswith(b'RIFF'):
        return False, 'הקובץ לא נמצא בימות (בדוק את מספר ההקלטה)'
    secs = 0
    try:
        byte_rate = struct.unpack('<I', head[28:32])[0]
        if byte_rate and size > 44:
            secs = int((size - 44) / byte_rate)
    except Exception:
        pass
    return True, secs


@admin_bp.route('/customers/<int:id>/manual-transcribe', methods=['POST'])
@login_required
def customer_manual_transcribe(id):
    """תמלול חוזר / הוספת הקלטה ידנית ללקוח: קובץ שמע שמעלים, או הקלטה מימות לפי
    מספר (למשל 1507 = /recordings/1507.wav). נוצרת הקלטה חדשה בכרטיס הלקוח והיא
    עוברת את המסלול הרגיל בדיוק: תמלול, חיוב מהארנק ושליחה במייל/פקס."""
    import uuid
    from services.transcribe import transcribe_async
    customer = Customer.query.get_or_404(id)
    back = redirect(url_for('admin.customer_detail', id=id) + '#manual-transcribe')
    tier = {'regular': 'gemini', 'professional': 'premium'}.get(request.form.get('tier', ''))
    if not tier:
        flash('יש לבחור סוג תמלול: רגיל או מקצועי')
        return back
    method = 'fax' if request.form.get('send_method') == 'fax' else 'email'
    target = (request.form.get('send_to') or '').strip()
    if not target:
        target = ((customer.fax if method == 'fax' else customer.email) or '').strip()
    if not target:
        flash('אין כתובת מייל/מספר פקס לשליחת התמלול')
        return back
    if method == 'email' and '@' not in target:
        flash('כתובת המייל לא תקינה')
        return back

    source = request.form.get('source')
    file_backup, source_filename = None, None
    if source == 'yemot':
        path = _normalize_yemot_path(request.form.get('yemot_path'))
        if not path:
            flash('מספר/נתיב ההקלטה בימות לא תקין. דוגמה: 1507')
            return back
        token = os.environ.get('YEMOT_TOKEN', '') or get_setting('yemot_token', '')
        if not token:
            flash('YEMOT_TOKEN לא מוגדר בשרת - אי אפשר למשוך מימות')
            return back
        rec_url = f'https://www.call2all.co.il/ym/api/DownloadFile?token={token}&path=ivr2:{path}'
        dup = (Recording.query.filter(Recording.rec_url.like(f'%path=ivr2:{path}'))
               .order_by(Recording.id.desc()).first())
        if dup and request.form.get('confirm_dup') != '1':
            who = dup.customer.name if dup.customer else 'לקוח לא ידוע'
            flash(f'⚠ ההקלטה {path} כבר קיימת במערכת (הקלטה #{dup.id}, {who}, סטטוס {dup.status}). '
                  f'אם בכל זאת לתמלל שוב - סמן "לתמלל למרות שכבר קיימת" ושלח שוב')
            return back
        ok, info = _yemot_probe(rec_url)
        if not ok:
            flash('⚠ ' + info + f' ({path})')
            return back
        duration = info
        source_filename = f'ימות {path}'
    elif source == 'file':
        # כמה קבצים יחד - כל קובץ הוא הקלטה נפרדת בכרטיס (תמלול, חיוב ושליחה לכל אחד)
        from routes.email_inbound import RECORDINGS_EMAIL_DIR, AUDIO_VIDEO_EXTENSIONS, _estimate_duration_seconds
        files = [f for f in request.files.getlist('audio_file') if f and f.filename]
        if not files:
            flash('לא נבחר קובץ')
            return back
        bad = [f.filename for f in files if os.path.splitext(f.filename)[1].lstrip('.').lower() not in AUDIO_VIDEO_EXTENSIONS]
        if bad:
            flash('סוג קובץ לא נתמך - יש להעלות קובצי שמע/וידאו בלבד: ' + ', '.join(bad[:5]))
            return back
        if len(files) > 30:
            flash('אפשר להעלות עד 30 קבצים בבת אחת')
            return back
        os.makedirs(RECORDINGS_EMAIL_DIR, exist_ok=True)
        maintenance_on = get_setting('maintenance_mode', '0') == '1'
        made = []
        for f in files:
            ext = os.path.splitext(f.filename)[1].lstrip('.').lower()
            filename = f'{uuid.uuid4().hex}.{ext}'
            filepath = os.path.join(RECORDINGS_EMAIL_DIR, filename)
            f.save(filepath)
            backup = None
            if os.path.getsize(filepath) <= 150 * 1024 * 1024:   # גיבוי ב-DB - הדיסק נמחק בכל דיפלוי
                with open(filepath, 'rb') as fh:
                    backup = fh.read()
            rec_url = f"{os.environ.get('APP_BASE_URL', '').rstrip('/')}/api/recordings-email/{filename}"
            duration = _estimate_duration_seconds(filepath) or 0
            rec = Recording(customer_id=customer.id, call_id=f'manual-{uuid.uuid4().hex[:12]}', duration_seconds=duration,
                            status='queued_maintenance' if maintenance_on else 'processing',
                            delivery_method=method, delivered_to=target, rec_url=rec_url,
                            source_filename=f.filename[:255], transcription_tier=tier,
                            language='he', output_language='he', file_data=backup)
            db.session.add(rec)
            db.session.commit()
            made.append(rec.id)
            if not maintenance_on:
                transcribe_async(call_id=rec.call_id, rec_url=rec_url, customer_id=customer.id,
                                 delivery_method=method, delivered_to=target, duration_seconds=duration,
                                 transcription_tier=tier, language='he', output_language='he')
        label = 'מקצועי' if tier == 'premium' else 'רגיל'
        ids = ', '.join(f'#{x}' for x in made)
        flash(f'מצב תחזוקה דלוק - {len(made)} הקלטות ({ids}) ייכנסו לתמלול {label} כשיכבה' if maintenance_on else
              f'✔ {len(made)} הקלטות ({ids}) נשלחו לתמלול {label} - כל אחת תחויב ותישלח ל-{target} בסיום')
        return back
    elif source == 'link':
        from services import portal_media as PM
        links = [x for x in re.split(r'\s+', request.form.get('link') or '') if x.strip()]
        if not links:
            flash(PM.LINK_HELP)
            return back
        bad = [x for x in links if not PM.link_kind(x)]
        if bad:
            flash(PM.LINK_HELP + ' - קישור לא נתמך: ' + bad[0][:120])
            return back
        if len(links) > 30:
            flash('אפשר עד 30 קישורים בבת אחת')
            return back
        made = []
        for link in links:
            rec = Recording(customer_id=customer.id, call_id=f'manual-{uuid.uuid4().hex[:12]}', duration_seconds=0,
                            status='processing', delivery_method=method, delivered_to=target, rec_url='',
                            source_filename=PM.link_name(link), transcription_tier=tier, language='he',
                            output_language='he')
            db.session.add(rec)
            db.session.commit()
            made.append(rec.id)
            threading.Thread(target=_manual_link_transcribe, args=(rec.id, link), daemon=True).start()
        ids = ', '.join(f'#{x}' for x in made)
        flash(f'✔ {len(made)} הקלטות ({ids}): מורידים את הקישורים ושולחים לתמלול '
              f'{"מקצועי" if tier == "premium" else "רגיל"} - כל אחת תחויב ותישלח ל-{target} בסיום')
        return back
    else:
        flash('יש לבחור מקור: העלאת קובץ, קישור או משיכה מימות')
        return back

    maintenance_on = get_setting('maintenance_mode', '0') == '1'
    call_id = f'manual-{uuid.uuid4().hex[:12]}'
    rec = Recording(
        customer_id=customer.id, call_id=call_id, duration_seconds=duration,
        status='queued_maintenance' if maintenance_on else 'processing',
        delivery_method=method, delivered_to=target, rec_url=rec_url,
        source_filename=source_filename, transcription_tier=tier,
        language='he', output_language='he', file_data=file_backup,
    )
    db.session.add(rec)
    db.session.commit()
    logging.getLogger(__name__).info(
        f'manual-transcribe: customer={customer.id} rec={rec.id} source={source} tier={tier} ~{duration}s')
    label = 'מקצועי' if tier == 'premium' else 'רגיל'
    if maintenance_on:
        flash(f'מצב תחזוקה דלוק - ההקלטה #{rec.id} תיכנס לתמלול {label} כשיכבה')
        return back
    transcribe_async(call_id=call_id, rec_url=rec_url, customer_id=customer.id,
                     delivery_method=method, delivered_to=target, duration_seconds=duration,
                     transcription_tier=tier, language='he', output_language='he')
    mins = f' (~{duration // 60} דק\')' if duration else ''
    flash(f'✔ הקלטה #{rec.id}{mins} נשלחה לתמלול {label} - תחויב ותישלח ל-{target} בסיום')
    return back


def _manual_link_transcribe(rec_id, link):
    """ברקע: הורדת הקישור (יוטיוב / קול הלשון / Drive / ג'מבו) לתיקיית ההקלטות, ואז המסלול הרגיל
    (transcribe_async: תמלול, חיוב ושליחה)."""
    from app import app as _app
    with _app.app_context():
        from services import portal_media as PM
        from services.transcribe import transcribe_async
        from routes.email_inbound import RECORDINGS_EMAIL_DIR, _estimate_duration_seconds
        rec = Recording.query.get(rec_id)
        try:
            path, name = PM.fetch_link(link, RECORDINGS_EMAIL_DIR)
        except Exception as e:
            log.warning(f'manual link {rec_id}: {e}')
            rec.status = 'error'
            rec.source_filename = f'{rec.source_filename} - {e}'[:255]
            db.session.commit()
            return
        if name:
            rec.source_filename = name[:255]
        rec.rec_url = f"{os.environ.get('APP_BASE_URL', '').rstrip('/')}/api/recordings-email/{os.path.basename(path)}"
        if os.path.getsize(path) <= 150 * 1024 * 1024:        # גיבוי ב-DB - הדיסק נמחק בכל דיפלוי
            with open(path, 'rb') as fh:
                rec.file_data = fh.read()
        duration = _estimate_duration_seconds(path) or 0
        rec.duration_seconds = duration
        if get_setting('maintenance_mode', '0') == '1':
            rec.status = 'queued_maintenance'
            db.session.commit()
            return
        db.session.commit()
        transcribe_async(call_id=rec.call_id, rec_url=rec.rec_url, customer_id=rec.customer_id,
                         delivery_method=rec.delivery_method, delivered_to=rec.delivered_to,
                         duration_seconds=duration, transcription_tier=rec.transcription_tier,
                         language='he', output_language='he')


@admin_bp.route('/recordings/<int:id>/download-audio')
@login_required
def download_audio(id):
    import requests as req
    recording = Recording.query.get_or_404(id)

    yemot_username = __import__('os').environ.get('YEMOT_USERNAME', '')
    yemot_password = __import__('os').environ.get('YEMOT_PASSWORD', '')

    call_id = recording.call_id or ''
    rec_url = f'https://www.call2all.co.il/ym/api/DownloadFile?username={yemot_username}&password={yemot_password}&path=ivr2:/recordings/{call_id}.wav'

    try:
        # User-Agent "רגיל" - ראו הערה מפורטת ב-routes/recording_proxy.py:
        # בלי זה ימות המשיח (או הגנה שיושבת לפניהם) מגיבים לפעמים עם שגיאת
        # 418 לבקשות שרת-לשרת "חשודות". אם השגיאה נמשכת גם עם ה-header הזה,
        # כדאי לבדוק שמשתני הסביבה YEMOT_USERNAME/YEMOT_PASSWORD אכן מוגדרים
        # נכון בריילוואי - אם הם ריקים, הבקשה נשלחת עם username/password ריקים.
        r = req.get(rec_url, timeout=60, headers={
            'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                            '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'),
        })
        r.raise_for_status()
        return send_file(
            io.BytesIO(r.content),
            mimetype='audio/wav',
            as_attachment=True,
            download_name=f'recording_{id}.wav'
        )
    except Exception as e:
        flash(f'שגיאה בהורדת ההקלטה: {e}')
        return redirect(url_for('admin.recording_detail', id=id))

@admin_bp.route('/recordings/<int:id>/play-audio')
@login_required
def play_audio(id):
    import requests as req
    import os
    recording = Recording.query.get_or_404(id)

    yemot_username = os.environ.get('YEMOT_USERNAME', '')
    yemot_password = os.environ.get('YEMOT_PASSWORD', '')

    call_id = recording.call_id or ''
    rec_url = f'https://www.call2all.co.il/ym/api/DownloadFile?username={yemot_username}&password={yemot_password}&path=ivr2:/recordings/{call_id}.wav'

    try:
        r = req.get(rec_url, timeout=60, headers={
            'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                            '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'),
        })
        r.raise_for_status()
        response = make_response(r.content)
        response.headers['Content-Type'] = 'audio/wav'
        response.headers['Content-Disposition'] = 'inline'
        return response
    except Exception as e:
        return jsonify({'error': str(e)}), 400

@admin_bp.route('/recordings/<int:id>/download-word')
@login_required
def download_word(id):
    """אותו קובץ Word בדיוק שהלקוח מקבל במייל (services/transcribe._build_word_doc)."""
    from services.transcribe import _build_word_doc
    recording = Recording.query.get_or_404(id)
    customer = Customer.query.get(recording.customer_id)
    if not recording.transcript:
        return 'אין עדיין תמלול להקלטה הזו', 404
    name = (customer.name or customer.phone) if customer else ''
    secs = recording.duration_seconds or 0
    call_time = None
    if recording.created_at:                       # שעת ההקלטה (שמורה ב-UTC) בשעון ישראל
        from datetime import timezone
        from zoneinfo import ZoneInfo
        call_time = recording.created_at.replace(tzinfo=timezone.utc).astimezone(ZoneInfo('Asia/Jerusalem'))
    from services import ai_summary as _AS
    output = io.BytesIO(_build_word_doc(name, f'{secs // 60}:{secs % 60:02d}',
                                        _AS.delivery_transcript(recording, recording.transcript, recording.summary),
                                        title=recording.source_filename or 'תמלול שיחה', call_time=call_time,
                                        summary=recording.summary or None))

    # נטפרי חוסמת קובץ Word שיורד ישירות מהאתר שלנו; כמו בפורטל המוסדות - עמוד HTML
    # שהקובץ מוטמע בתוכו, וההורדה קורית בדפדפן עצמו (routes/download_utils)
    from routes.download_utils import render_data_uri_download_page
    who = (customer.name or customer.phone) if customer else ''
    date = recording.created_at.strftime('%d-%m-%Y') if recording.created_at else str(id)
    return render_data_uri_download_page(
        output.getvalue(), f'תמלול - {who} - {date}.docx'.replace('/', '-'),
        mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    )


@admin_bp.route('/recordings/<int:id>/listen')
@login_required
def recording_listen(id):
    """השמעה בנגן / הורדה של הקלטה. נטפרי חוסמת שמע שמגיע מהאתר שלנו, אז הקלטה
    מהטלפון מופנית ישר לימות (המפתח המוגבל להורדה בלבד - routes/recording_proxy).
    הקלטה שהגיעה במייל נמצאת אצלנו - מוגשת כמו שהיא (משוחזרת מה-DB אם נמחקה מהדיסק)."""
    from routes.recording_proxy import _best_yemot_url
    rec = Recording.query.get_or_404(id)
    url = (rec.rec_url or '').strip()
    if '/api/recordings-email/' in url:
        ok, why = _recording_source_available(rec)       # משחזר לדיסק מה-DB במידת הצורך
        if not ok:
            return why, 404
        from routes.email_inbound import RECORDINGS_EMAIL_DIR
        from flask import send_from_directory
        return send_from_directory(os.path.abspath(RECORDINGS_EMAIL_DIR), url.rsplit('/', 1)[-1],
                                   as_attachment=bool(request.args.get('download')),
                                   download_name=rec.source_filename or None)
    target = _best_yemot_url(rec)
    if not target:
        return 'אין קובץ שמע להקלטה הזו', 404
    return redirect(target, code=302)


@admin_bp.route('/recordings/<int:id>/text')
@login_required
def recording_text(id):
    """התמלול והסיכום - נטענים רק בלחיצה בכרטיס ההקלטה (לא חלק מה-HTML של הדף)."""
    rec = Recording.query.get_or_404(id)
    resp = jsonify({'transcript': rec.transcript or '', 'summary': rec.summary or ''})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@admin_bp.route('/recordings/live')
@login_required
def recordings_live():
    """הלוח החי (templates/admin/_rec_live.html): מצב עדכני של ההקלטות שבטיפול,
    והאם נכנסו הקלטות חדשות מאז שהדף נטען."""
    ids = [int(x) for x in (request.args.get('ids') or '').split(',') if x.strip().isdigit()][:200]
    rows = {}
    if ids:
        tpl = "{% include 'admin/_rec_status.html' %}"
        from flask import render_template_string
        for rec in Recording.query.options(*_light(Recording)).filter(Recording.id.in_(ids)).all():
            rows[rec.id] = {
                'st': render_template_string(tpl, rec=rec),
                'cost': '₪%.2f' % (rec.cost or 0),
                'dur': '%d:%02d' % ((rec.duration_seconds or 0) // 60, (rec.duration_seconds or 0) % 60),
            }
    newer = 0
    after = request.args.get('after', '')
    scope = request.args.get('scope', '')
    if after.isdigit():
        q = Recording.query.filter(Recording.id > int(after))
        if scope.isdigit():
            q = q.filter(Recording.customer_id == int(scope))
        elif scope != 'all':
            q = None
        newer = q.count() if q is not None else 0
    resp = jsonify({'rows': rows, 'newer': newer})
    resp.headers['Cache-Control'] = 'no-store'
    return resp

@admin_bp.route('/recordings/cleanup', methods=['POST'])
@login_required
def cleanup_old_recordings():
    cutoff = datetime.utcnow() - timedelta(days=30)
    old = Recording.query.filter(Recording.created_at < cutoff).all()
    count = 0
    for rec in old:
        rec.transcript = None
        rec.summary = None
        count += 1
    db.session.commit()
    flash(f'נמחקו תמלולים של {count} הקלטות ישנות')
    return redirect(url_for('admin.recordings'))

@admin_bp.route('/reports')
@login_required
def reports():
    monthly = db.session.query(
        func.to_char(Transaction.created_at, 'YYYY-MM').label('month'),
        func.sum(Transaction.amount).label('revenue')
    ).filter(Transaction.type == 'charge').group_by('month').order_by('month').all()
    top_customers = db.session.query(
        Customer,
        func.sum(Transaction.amount).label('total_spend')
    ).join(Transaction).filter(
        Transaction.type == 'debit'
    ).group_by(Customer.id).order_by(func.sum(Transaction.amount).desc()).limit(10).all()

    return render_template('admin/reports.html',
        monthly=monthly, top_customers=top_customers)

@admin_bp.route('/change-password', methods=['POST'])
@login_required
def change_password():
    # הסיסמה מוגדרת רק במשתנה הסביבה ADMIN_PASSWORD (Railway) - לא משתנה מכאן
    flash('סיסמת המנהל מוגדרת במשתני הסביבה בשרת (ADMIN_PASSWORD) ואי אפשר לשנות אותה מכאן')
    return redirect(url_for('admin.settings'))


@admin_bp.route('/settings/promo', methods=['POST'])
@login_required
def promo_settings_save():
    """מבצע דקות תמלול רגיל חינם בכל יום - הפעלה, למי, עד מתי, כמה דקות."""
    set_setting('promo_free_on', '1' if request.form.get('promo_free_on') == '1' else '0')
    set_setting('promo_free_scope', 'all' if request.form.get('promo_free_scope') == 'all' else 'marked')
    until = (request.form.get('promo_free_until') or '').strip()
    set_setting('promo_free_until', until if re.fullmatch(r'\d{4}-\d{2}-\d{2}', until) else '')
    try:
        mins = max(1, min(600, int(float(request.form.get('promo_free_minutes') or 20))))
    except ValueError:
        mins = 20
    set_setting('promo_free_minutes', str(mins))
    set_setting('promo_free_needs_balance', '0' if request.form.get('promo_free_needs_balance') == '0' else '1')
    set_setting('promo_free_ask_first', '1' if request.form.get('promo_free_ask_first') == '1' else '0')
    set_setting('ivr_intro_002_on', '1' if request.form.get('intro002') == '1' else '0')
    flash('✔ הגדרות המבצע נשמרו')
    return redirect(url_for('admin.settings') + '#promo')


def _portal_info(customer):
    """מצב האזור האישי של הלקוח (/my) לכרטיס הלקוח."""
    from services import customer_auth as CA
    acc = customer.account
    return {'mode': CA.portal_mode(), 'private': CA.is_private_customer(customer), 'enabled': bool(acc and acc.enabled),
            'allowed': CA.portal_allowed(customer), 'has_pw': bool(acc and acc.password_hash),
            'google': bool(acc and acc.google_id), 'last': acc.last_login_at if acc else None,
            'locked': CA.locked(acc), 'has_email': bool((customer.email or '').strip())}


@admin_bp.route('/settings/transcribe-engine', methods=['POST'])
@login_required
def transcribe_engine_save():
    eng = request.form.get('engine')
    set_setting('transcribe_engine', eng if eng in ('v1', 'v2', 'v3', 'transcribe') else 'v2')
    rm = request.form.get('route_mode')
    if rm in ('auto', 'torah', 'simple'):
        set_setting('transcribe_route_mode', rm)
    if request.form.get('_v3_opts') == '1':
        _m = request.form.get('v3_model')
        set_setting('transcribe_v3_model', _m if _m in ('flash', 'think', 'flash36', 'pro') else 'flash')
        set_setting('transcribe_v3_slow', '1' if request.form.get('v3_slow') == '1' else '0')
        set_setting('transcribe_v3_clean', '1' if request.form.get('v3_clean') == '1' else '0')
        set_setting('transcribe_v3_brief', '1' if request.form.get('v3_brief') == '1' else '0')
        set_setting('vad_enabled', '1' if request.form.get('vad_enabled') == '1' else '0')
    flash('✔ מנוע התמלול נשמר - חל מהתמלול הבא')
    return redirect(url_for('admin.settings') + '#engine')


@admin_bp.route('/settings/customer-portal', methods=['POST'])
@login_required
def customer_portal_mode_save():
    mode = request.form.get('mode')
    set_setting('customer_portal_mode', mode if mode in ('off', 'marked', 'all') else 'off')
    set_setting('customer_signup_on', '1' if request.form.get('signup') == '1' else '0')
    set_setting('phone_link_ivr_on', '1' if request.form.get('phone_link') == '1' else '0')
    set_setting('auto_topup_on', '1' if request.form.get('auto_topup') == '1' else '0')
    rt = request.form.get('receipt_type') or ''
    set_setting('nedarim_receipt_type', rt if rt in ('', '400', '320', '405') else '')
    flash('✔ הגדרת האזור האישי ללקוחות נשמרה')
    return redirect(url_for('admin.settings') + '#customer-portal')


@admin_bp.route('/customers/<int:id>/portal', methods=['POST'])
@login_required
def customer_portal_action(id):
    """סימון לקוח לאזור האישי / ניתוק מכל המכשירים / איפוס סיסמה / ביטול נעילה."""
    from services import customer_auth as CA
    from models import CustomerDevice
    customer = Customer.query.get_or_404(id)
    action = request.form.get('action')
    acc = CA.account_for(customer)
    if action == 'enable':
        acc.enabled = True
        msg = '✔ הלקוח סומן לאזור האישי'
    elif action == 'disable':
        acc.enabled = False
        acc.session_ver = (acc.session_ver or 0) + 1
        msg = '✔ הסימון הוסר והלקוח נותק'
    elif action == 'logout_all':
        acc.session_ver = (acc.session_ver or 0) + 1
        CustomerDevice.query.filter_by(customer_id=customer.id, revoked=False).update({CustomerDevice.revoked: True})
        msg = '✔ הלקוח נותק מכל המכשירים'
    elif action == 'reset_password':
        acc.password_hash = None
        acc.google_id = None
        acc.google_email = None
        acc.session_ver = (acc.session_ver or 0) + 1
        CustomerDevice.query.filter_by(customer_id=customer.id, revoked=False).update({CustomerDevice.revoked: True})
        msg = '✔ הסיסמה אופסה - בכניסה הבאה הלקוח ייכנס בקוד למייל ויבחר סיסמה חדשה'
    elif action == 'unlock':
        CA.clear_fails(acc)
        msg = '✔ הנעילה בוטלה'
    else:
        msg = 'פעולה לא מוכרת'
    db.session.commit()
    flash(msg)
    return redirect(url_for('admin.customer_detail', id=id) + '#portal')


@admin_bp.route('/customers/<int:id>/promo', methods=['POST'])
@login_required
def customer_promo_toggle(id):
    customer = Customer.query.get_or_404(id)
    customer.promo_free = request.form.get('promo_free') == '1'
    db.session.commit()
    flash('✔ הלקוח סומן למבצע' if customer.promo_free else '✔ הסימון למבצע הוסר')
    return redirect(url_for('admin.customer_detail', id=id) + '#billing')


_ROUTE_NAMES = {'torah': 'תמיד תורני', 'simple': 'תמיד פשוט', 'mixed': 'מעורב'}


@admin_bp.route('/customers/<int:id>/transcribe-route', methods=['POST'])
@login_required
def customer_transcribe_route(id):
    """מסלול תמלול ב-v3 ללקוח: ריק = לפי ההגדרה הכללית."""
    customer = Customer.query.get_or_404(id)
    r = request.form.get('transcribe_route')
    customer.transcribe_route = r if r in _ROUTE_NAMES else None
    if 'transcribe_terms' in request.form:
        from services.transcribe_v3 import TERMS_MAX
        _t = re.sub(r'[<>{}`\\]', '', request.form.get('transcribe_terms') or '').strip()[:TERMS_MAX]
        customer.transcribe_terms = _t or None
    db.session.commit()
    flash('✔ נשמר. מסלול התמלול: ' + _ROUTE_NAMES.get(customer.transcribe_route, 'לפי ההגדרה הכללית'))
    return redirect(url_for('admin.customer_detail', id=id) + '#billing')


@admin_bp.route('/institutions/<int:inst_id>/transcribe-route', methods=['POST'])
@login_required
def institution_transcribe_route(inst_id):
    from models import Institution
    inst = Institution.query.get_or_404(inst_id)
    r = request.form.get('transcribe_route')
    inst.transcribe_route = r if r in _ROUTE_NAMES else None
    if 'transcribe_terms' in request.form:
        from services.transcribe_v3 import TERMS_MAX
        _t = re.sub(r'[<>{}`\\]', '', request.form.get('transcribe_terms') or '').strip()[:TERMS_MAX]
        inst.transcribe_terms = _t or None
    db.session.commit()
    flash('✔ נשמר. מסלול התמלול של המוסד: ' + _ROUTE_NAMES.get(inst.transcribe_route, 'לפי ההגדרה הכללית'))
    return redirect(url_for('admin.institution_detail', inst_id=inst_id))


@admin_bp.route('/settings/slow-pages/clear', methods=['POST'])
@login_required
def clear_slow_pages():
    s = Settings.query.filter_by(key='slow_pages').first()
    if s:
        s.value = '[]'
        db.session.commit()
    flash('✔ הרשימה נוקתה')
    return redirect(url_for('admin.settings') + '#slow-pages')


@admin_bp.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    if request.method == 'POST':
        set_setting('price_per_20min_basic', request.form.get('price_per_20min_basic', '0.90'))
        set_setting('price_per_20min_premium', request.form.get('price_per_20min_premium', '1.90'))
        set_setting('price_per_20min_video', request.form.get('price_per_20min_video', '1.50'))
        set_setting('price_per_20min_excel', request.form.get('price_per_20min_excel', '1.50'))
        set_setting('price_per_20min_phone_edit', (request.form.get('price_per_20min_phone_edit') or '').strip())
        for _k in ('basic', 'premium', 'video', 'excel', 'phone_edit', 'summary'):
            set_setting(f'price_per_5min_{_k}', (request.form.get(f'price_per_5min_{_k}') or '').strip())
        set_setting('price_per_20min_summary', request.form.get('price_per_20min_summary') or '0.30')
        set_setting('fax_surcharge_5min', request.form.get('fax_surcharge_5min') or '0.30')
        set_setting('price_per_1000_chars_ocr', request.form.get('price_per_1000_chars_ocr', '0.10'))
        set_setting('ocr_engine', request.form.get('ocr_engine', 'gemini'))
        set_setting('manuscript_char_unit_size', request.form.get('manuscript_char_unit_size', '1000'))
        set_setting('price_per_manuscript_char_unit', request.form.get('price_per_manuscript_char_unit', '0.10'))
        set_setting('price_manuscript_proofing', request.form.get('price_manuscript_proofing', '5.00'))
        # מיילים לאחרים (שלוחה 1 ← 6) ומשימות (שלוחה 1 ← 5)
        set_setting('price_per_5min_email_out', request.form.get('price_per_5min_email_out') or '0.30')
        set_setting('price_per_2min_task', request.form.get('price_per_2min_task') or '0.30')
        set_setting('task_fax_price', request.form.get('task_fax_price') or '1.00')
        set_setting('email_out_daily_limit', request.form.get('email_out_daily_limit') or '30')
        if 'dial_url_template' in request.form:
            _tpl = (request.form.get('dial_url_template') or '').strip()
            set_setting('dial_url_template', _tpl if '{phone}' in _tpl else 'tel:{phone}')
        if request.form.get('_features_field') == '1':
            set_setting('email_out_enabled', '1' if request.form.get('email_out_enabled') == '1' else '0')
            set_setting('tasks_enabled', '1' if request.form.get('tasks_enabled') == '1' else '0')
            set_setting('excel_enabled', '1' if request.form.get('excel_enabled') == '1' else '0')
            set_setting('phone_edit_enabled', '1' if request.form.get('phone_edit_enabled') == '1' else '0')
            set_setting('ai_summary_on', '1' if request.form.get('ai_summary_on') == '1' else '0')
            set_setting('speakers_always_on', '1' if request.form.get('speakers_always_on') == '1' else '0')
        set_setting('yemot_token', request.form.get('yemot_token', ''))
        set_setting('nedarim_mosad_number', request.form.get('nedarim_mosad_number', ''))
        set_setting('nedarim_api_password', request.form.get('nedarim_api_password', ''))
        # הגדרות בונוס - עד 3 רמות
        for i in range(1, 4):
            set_setting(f'bonus_threshold_{i}', request.form.get(f'bonus_threshold_{i}', ''))
            set_setting(f'bonus_amount_{i}', request.form.get(f'bonus_amount_{i}', ''))
        set_setting('min_balance', request.form.get('min_balance', '5'))
        if request.form.get('_topup_field') == '1':
            set_setting('allow_student_self_topup', '1' if request.form.get('allow_student_self_topup') == '1' else '0')
        flash('הגדרות נשמרו בהצלחה')
        return redirect(url_for('admin.settings'))

    current_settings = {
        'price_per_20min_basic': get_setting('price_per_20min_basic', '0.90'),
        'price_per_20min_premium': get_setting('price_per_20min_premium', '1.90'),
        'price_per_20min_video': get_setting('price_per_20min_video', '1.50'),
        'price_per_20min_excel': get_setting('price_per_20min_excel', '1.50'),
        'price_per_5min_basic': get_setting('price_per_5min_basic', ''),
        'price_per_5min_premium': get_setting('price_per_5min_premium', ''),
        'price_per_5min_video': get_setting('price_per_5min_video', ''),
        'price_per_5min_excel': get_setting('price_per_5min_excel', ''),
        'price_per_20min_phone_edit': get_setting('price_per_20min_phone_edit', ''),
        'price_per_5min_phone_edit': get_setting('price_per_5min_phone_edit', ''),
        'excel_enabled': get_setting('excel_enabled', '1'),
        'phone_edit_enabled': get_setting('phone_edit_enabled', '1'),
        'ai_summary_on': get_setting('ai_summary_on', '0'),
        'speakers_always_on': get_setting('speakers_always_on', '1'),
        'price_per_20min_summary': get_setting('price_per_20min_summary', '0.30'),
        'price_per_5min_summary': get_setting('price_per_5min_summary', ''),
        'fax_surcharge_5min': get_setting('fax_surcharge_5min', '0.30'),
        'price_per_1000_chars_ocr': get_setting('price_per_1000_chars_ocr', '0.10'),
        'ocr_engine': get_setting('ocr_engine', 'gemini'),
        'manuscript_char_unit_size': get_setting('manuscript_char_unit_size', '1000'),
        'price_per_manuscript_char_unit': get_setting('price_per_manuscript_char_unit', '0.10'),
        'price_manuscript_proofing': get_setting('price_manuscript_proofing', '5.00'),
        'price_per_5min_email_out': get_setting('price_per_5min_email_out', '0.30'),
        'price_per_2min_task': get_setting('price_per_2min_task', '0.30'),
        'task_fax_price': get_setting('task_fax_price', '1.00'),
        'email_out_daily_limit': get_setting('email_out_daily_limit', '30'),
        'dial_url_template': get_setting('dial_url_template', '') or 'tel:{phone}',
        'email_out_enabled': get_setting('email_out_enabled', '0'),
        'tasks_enabled': get_setting('tasks_enabled', '0'),
        'yemot_token': get_setting('yemot_token', ''),
        'nedarim_mosad_number': get_setting('nedarim_mosad_number', ''),
        'nedarim_api_password': get_setting('nedarim_api_password', ''),
        'bonus_thresholds': [
            {'threshold': get_setting(f'bonus_threshold_{i}', ''), 'amount': get_setting(f'bonus_amount_{i}', '')}
            for i in range(1, 4)
        ],
        'allow_student_self_topup': get_setting('allow_student_self_topup', '0') == '1',
        'min_balance': get_setting('min_balance', '5'),
    }
    import json as _json
    try:
        slow_pages = _json.loads(get_setting('slow_pages', '') or '[]')
    except Exception:
        slow_pages = []
    from services import pricing as _P
    from sqlalchemy import func as _f
    promo = dict(_P.promo_settings())
    promo['intro002'] = get_setting('ivr_intro_002_on', '0') == '1'
    _start = _P._il_now().replace(hour=0, minute=0, second=0, microsecond=0)
    from zoneinfo import ZoneInfo as _Z
    _start = _start.astimezone(_Z('UTC')).replace(tzinfo=None)
    promo_stats = {
        'marked': Customer.query.filter(Customer.promo_free.is_(True)).count(),
        'today_customers': db.session.query(_f.count(_f.distinct(Recording.customer_id))).filter(
            Recording.promo_free_seconds > 0, Recording.created_at >= _start).scalar() or 0,
        'today_recordings': Recording.query.filter(Recording.promo_free_seconds > 0, Recording.created_at >= _start).count(),
        'expired': bool(promo['until'] and _P._il_now().strftime('%Y-%m-%d') > promo['until']),
    }
    from models import CustomerAccount
    from services import customer_auth as _CA
    portal = {'engine': get_setting('transcribe_engine', 'v2') or 'v2',
              'route_mode': get_setting('transcribe_route_mode', 'auto') or 'auto',
              'v3_model': get_setting('transcribe_v3_model', 'flash') or 'flash',
              'v3_slow': get_setting('transcribe_v3_slow', '0') == '1',
              'v3_clean': get_setting('transcribe_v3_clean', '0') == '1',
              'v3_brief': get_setting('transcribe_v3_brief', '1') != '0',
              'vad': get_setting('vad_enabled', '1') != '0',
              'signup': get_setting('customer_signup_on', '0') == '1',
              'phone_link': get_setting('phone_link_ivr_on', '0') == '1',
              'auto_topup': get_setting('auto_topup_on', '0') == '1',
              'receipt_type': get_setting('nedarim_receipt_type', '') or '',
              'mode': _CA.portal_mode(),
              'marked': CustomerAccount.query.filter(CustomerAccount.enabled.is_(True)).count(),
              'active': CustomerAccount.query.filter(CustomerAccount.password_hash.isnot(None)).count()}
    return render_template('admin/settings.html', settings=current_settings, slow_pages=slow_pages,
                           promo=promo, promo_stats=promo_stats, portal=portal)


@admin_bp.route('/maintenance')
@login_required
def maintenance():
    from services import maintenance as MT
    from zoneinfo import ZoneInfo
    def il(iso):
        try:
            return datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).astimezone(ZoneInfo('Asia/Jerusalem'))
        except (TypeError, ValueError):
            return None
    deploys = []
    for d in MT.deploy_log():
        p_at, u_at, f_at = il(d.get('pushed_at')), il(d.get('up_at')), il(d.get('failed_at'))
        dur = None
        if p_at and u_at:
            sec = int((u_at - p_at).total_seconds())
            dur = f'{sec // 60}:{sec % 60:02d}'
        deploys.append({**d, 'pushed': p_at, 'up': u_at, 'failed': f_at, 'dur': dur})
    return render_template('admin/maintenance.html',
                            maintenance_mode=(get_setting('maintenance_mode', '0') == '1'),
                            auto_off=(get_setting('maintenance_auto_off', '1') == '1'), deploys=deploys)


@admin_bp.route('/maintenance/status')
@login_required
def maintenance_status():
    from services.job_tracker import snapshot
    from models import Recording, OcrResult
    data = snapshot()
    data['maintenance_mode'] = (get_setting('maintenance_mode', '0') == '1')
    data['queued_calls'] = Recording.query.filter_by(status='queued_maintenance').count()
    data['queued_ocr'] = OcrResult.query.filter_by(status='queued_maintenance').count()
    from models import OutgoingEmail
    data['queued_email_out'] = OutgoingEmail.query.filter_by(status='queued').count()
    data['auto_off'] = get_setting('maintenance_auto_off', '1') == '1'
    data['on_source'] = get_setting('maintenance_on_source', '')
    return jsonify(data)


@admin_bp.route('/maintenance/toggle', methods=['POST'])
@login_required
def maintenance_toggle():
    from services import maintenance as MT
    turn_on = request.form.get('enable') == '1'
    released = MT.set_mode(turn_on) or {'calls': 0, 'ocr': 0, 'email_out': 0}
    return jsonify({
        'ok': True, 'maintenance_mode': turn_on,
        'released': released['calls'],  # תאימות לאחור לשם השדה הקיים
        'released_calls': released['calls'],
        'released_ocr': released['ocr'],
        'released_email_out': released['email_out'],
    })


@admin_bp.route('/maintenance/auto-off', methods=['POST'])
@login_required
def maintenance_auto_off_toggle():
    set_setting('maintenance_auto_off', '1' if request.form.get('enable') == '1' else '0')
    return jsonify({'ok': True})


@admin_bp.route('/maintenance/clear-stale', methods=['POST'])
@login_required
def maintenance_clear_stale():
    from services.job_tracker import clear_stale
    n = clear_stale()
    return jsonify({'ok': True, 'cleared': n})


@admin_bp.route('/api/stats')
@login_required
def api_stats():
    last_30 = []
    for i in range(29, -1, -1):
        day = datetime.utcnow().date() - timedelta(days=i)
        revenue = db.session.query(func.sum(Transaction.amount)).filter(
            Transaction.type == 'charge',
            func.date(Transaction.created_at) == day
        ).scalar() or 0
        recordings = Recording.query.filter(
            func.date(Recording.created_at) == day
        ).count()
        last_30.append({'date': str(day), 'revenue': float(revenue), 'recordings': recordings})
    return jsonify(last_30)
@admin_bp.route('/messages')
@login_required
def manager_messages():
    status_filter = request.args.get('status', '')
    # מסננים החוצה הודעות "משוריינות" שמעולם לא הוקלטו בפועל (הלקוח ניתק לפני
    # שהקליט, או הקיש סולמית בלי להשאיר תוכן) - ל-Yemot עדיין דרוש שריון ID
    # מראש כדי שמספר ההודעה בשלוחה יתאים למספר בממשק, אבל אין סיבה להציג
    # רשומות בלי rec_url בפועל כאילו הן הודעות אמיתיות.
    from sqlalchemy import or_, and_
    query = ManagerMessage.query.filter(or_(
        and_(ManagerMessage.rec_url.isnot(None), ManagerMessage.rec_url != ''),
        ManagerMessage.source != 'ivr',
    ))
    # ברירת מחדל: רק החדשות (לא "בטיפול" ולא "טופל"). status=all - הכל
    if not status_filter:
        status_filter = 'new'
    if status_filter != 'all':
        query = query.filter_by(status=status_filter)
    counts = _message_tab_counts()
    q_search = (request.args.get('q') or '').strip()
    tab = request.args.get('tab')
    if q_search:
        tab = 'search'
    elif not tab:
        # כניסה בלי לבחור לשונית - הלשונית הראשונה שיש בה הודעות חדשות
        tab = next((k for k in ('phone', 'customers', 'inbox', 'nedarim', 'institutions') if counts.get(k)), 'phone')
    show_all = request.args.get('show') == 'all'      # בתיבה הכללית ובנדרים פלוס: ברירת מחדל - רק שלא טופלו
    # רק בלשונית הטלפון, ו-100 בכל עמוד (קודם נטענו כל ההודעות אי פעם, גם בלשוניות האחרות)
    PER = 100
    page = max(1, request.args.get('page', 1, type=int))
    total = query.count() if tab == 'phone' else 0
    pages = max(1, (total + PER - 1) // PER)
    page = min(page, pages)
    messages = (query.order_by(ManagerMessage.created_at.desc()).offset((page - 1) * PER).limit(PER).all()
                if tab == 'phone' else [])
    # טלפון -> מספר לקוח (גם טלפון נוסף של לקוח), כדי שהטלפון יהיה קישור לכרטיס הלקוח
    from models import CustomerPhone
    phones = {m.phone for m in messages if m.phone}
    customer_ids = {}
    if phones:
        for row in CustomerPhone.query.filter(CustomerPhone.phone.in_(phones)).with_entities(
                CustomerPhone.phone, CustomerPhone.customer_id):
            customer_ids[row[0]] = row[1]
        for row in Customer.query.filter(Customer.phone.in_(phones)).with_entities(Customer.phone, Customer.id):
            customer_ids[row[0]] = row[1]
    if tab not in ('phone', 'inbox', 'customers', 'nedarim', 'institutions', 'search'):
        tab = 'phone'
    ctx = dict(messages=messages, status_filter=status_filter, timedelta=timedelta, page=page, pages=pages, total=total,
               customer_ids=customer_ids, tab=tab, counts=counts, q_search=q_search, show_all=show_all)
    if tab == 'search':
        ctx['results'] = _search_admin_messages(q_search)
    elif tab == 'inbox':
        from models import GeneralInboxMessage
        q = GeneralInboxMessage.query.order_by(GeneralInboxMessage.is_read.asc(), GeneralInboxMessage.updated_at.desc())
        if not show_all:
            q = q.filter(GeneralInboxMessage.is_read.is_(False))
        total = q.count()
        pages = max(1, (total + PER - 1) // PER)
        page = min(max(1, request.args.get('page', 1, type=int)), pages)
        ctx.update(threads=q.offset((page - 1) * PER).limit(PER).all(), page=page, pages=pages, total=total)
    elif tab == 'customers':
        ctx.update(_customer_threads_overview())
    elif tab == 'institutions':
        ctx['inst_threads'] = _institution_chats_overview()
    elif tab == 'nedarim':
        from models import NedarimMessage
        from services import nedarim_messages as NM
        from services.customer_phones import find_customer_by_phone
        nq = NedarimMessage.query
        if not show_all:
            nq = nq.filter(NedarimMessage.is_read.is_(False))
        nmsgs = nq.order_by(NedarimMessage.is_read.asc(), NedarimMessage.nedarim_id.desc()).limit(300).all()
        ncust = {}
        for m in nmsgs:
            ph = re.sub(r'\D', '', m.client_phone or '')
            if ph and ph not in ncust:
                try:
                    c = find_customer_by_phone(ph)
                except Exception:
                    c = None
                ncust[ph] = c.id if c else None
        from services import nedarim_commands as NC
        ctx.update(nedarim_cmd_locked=NC.is_locked())
        ctx.update(nedarim_msgs=nmsgs, nedarim_customers=ncust, nedarim_configured=NM.is_configured(),
                   nedarim_error=NM.last_error(), nedarim_last_poll=get_setting('nedarim_msgs_last_poll', ''),
                   nedarim_record_url=NM.RECORD_URL)
    return render_template('admin/manager_messages.html', **ctx)


def _safe_back():
    """חזרה לעמוד שממנו סומן "טופל" (למשל כרטיס הלקוח) - רק כתובת פנימית בממשק הניהול."""
    b = (request.form.get('back') or '').strip()
    return b if re.fullmatch(r'/admin/[\w\-/?=&#.%]*', b) else None


def _search_admin_messages(q):
    """חיפוש בכל ההודעות למנהל: לפי לקוח (טלפון / שם / מייל) או לפי תוכן. מחזיר רשימה ממוינת מהחדש לישן."""
    from sqlalchemy import or_
    from models import GeneralInboxMessage, InboxMessage, CustomerMessage, NedarimMessage, InstitutionChatMessage, Institution
    q = (q or '').strip()
    if len(q) < 2:
        return []
    like = f'%{q}%'
    digits = re.sub(r'\D', '', q)
    dlike = f'%{digits}%' if len(digits) >= 4 else None
    out = []
    LIM = 60
    # לקוחות שמתאימים לחיפוש (טלפון / שם / מייל) - כל ההודעות שלהם
    cq = [Customer.name.ilike(like), Customer.email.ilike(like)]
    if dlike:
        cq.append(Customer.phone.ilike(dlike))
    cust = {c.id: c for c in Customer.query.filter(or_(*cq)).limit(300).all()}
    # טלפון
    mq = [ManagerMessage.name.ilike(like), ManagerMessage.email.ilike(like), ManagerMessage.transcript.ilike(like),
          ManagerMessage.admin_note.ilike(like)]
    if dlike:
        mq.append(ManagerMessage.phone.ilike(dlike))
    if cust:
        mq.append(ManagerMessage.phone.in_([c.phone for c in cust.values() if c.phone]))
    for m in ManagerMessage.query.filter(or_(*mq), or_(ManagerMessage.rec_url.isnot(None), ManagerMessage.source != 'ivr')) \
            .order_by(ManagerMessage.created_at.desc()).limit(LIM).all():
        out.append({'kind': 'phone', 'icon': '📞', 'kind_name': 'הודעת טלפון', 'at': m.created_at,
                    'who': ' '.join(x for x in [m.name or '', m.phone or ''] if x), 'text': m.transcript or '',
                    'note': m.admin_note or '', 'open': m.status != 'done', 'url': f'/admin/messages?tab=phone&status=all#row-{m.id}'})
    # הודעות מלקוחות (מיילים בשיחות)
    cmq = [CustomerMessage.body.ilike(like), CustomerMessage.subject.ilike(like), CustomerMessage.handled_note.ilike(like)]
    if cust:
        cmq.append(CustomerMessage.customer_id.in_(list(cust)))
    for m in CustomerMessage.query.filter(or_(*cmq)).order_by(CustomerMessage.created_at.desc()).limit(LIM).all():
        c = cust.get(m.customer_id) or Customer.query.get(m.customer_id)
        out.append({'kind': 'thread', 'icon': '💬', 'kind_name': 'הודעה מלקוח' if m.direction == 'in' else 'תשובה שלנו ללקוח',
                    'at': m.created_at, 'who': ' '.join(x for x in [(c.name if c else '') or '', (c.phone if c else '') or ''] if x),
                    'text': ((m.subject + ' - ') if m.subject else '') + (m.body or ''), 'note': m.handled_note or '',
                    'open': m.direction == 'in' and not m.is_read, 'url': f'/admin/customers/{m.customer_id}#thread-{m.thread_id}'})
    # תיבה כללית
    gq = or_(GeneralInboxMessage.from_email.ilike(like), GeneralInboxMessage.subject.ilike(like),
             GeneralInboxMessage.handled_note.ilike(like),
             GeneralInboxMessage.id.in_(db.session.query(InboxMessage.thread_id).filter(InboxMessage.body.ilike(like))))
    for t in GeneralInboxMessage.query.filter(gq).order_by(GeneralInboxMessage.updated_at.desc()).limit(LIM).all():
        out.append({'kind': 'inbox', 'icon': '📥', 'kind_name': 'תיבה כללית', 'at': t.updated_at or t.created_at,
                    'who': t.from_email, 'text': t.subject or '(ללא נושא)', 'note': t.handled_note or '',
                    'open': not t.is_read, 'url': url_for('admin.inbox_thread_detail', id=t.id)})
    # נדרים פלוס
    nq = [NedarimMessage.client_name.ilike(like), NedarimMessage.message.ilike(like), NedarimMessage.handled_note.ilike(like)]
    if dlike:
        nq.append(NedarimMessage.client_phone.ilike(dlike))
    for m in NedarimMessage.query.filter(or_(*nq)).order_by(NedarimMessage.created_at.desc()).limit(LIM).all():
        out.append({'kind': 'nedarim', 'icon': '💳', 'kind_name': 'נדרים פלוס', 'at': m.created_at,
                    'who': ' '.join(x for x in [m.client_name or '', m.client_phone or ''] if x), 'text': m.message or '',
                    'note': m.handled_note or '', 'open': not m.is_read, 'url': '/admin/messages?tab=nedarim&show=all'})
    # מוסדות
    iq = or_(InstitutionChatMessage.body.ilike(like), Institution.name.ilike(like))
    for m, inst in db.session.query(InstitutionChatMessage, Institution).join(
            Institution, Institution.id == InstitutionChatMessage.institution_id).filter(iq) \
            .order_by(InstitutionChatMessage.created_at.desc()).limit(LIM).all():
        out.append({'kind': 'institution', 'icon': '🏫', 'kind_name': 'מוסד' if m.direction == 'in' else 'תשובה שלנו למוסד',
                    'at': m.created_at, 'who': inst.name, 'text': m.body or '', 'note': '',
                    'open': m.direction == 'in' and not m.is_read, 'url': url_for('admin.institution_chat', inst_id=inst.id)})
    out.sort(key=lambda r: r['at'] or datetime.min, reverse=True)
    return out


@admin_bp.route('/nedarim-messages/refresh', methods=['POST'])
@login_required
def nedarim_messages_refresh():
    """בדיקה מיידית של הודעות חדשות בנדרים פלוס (בלי לחכות 10 דקות)."""
    from services import nedarim_messages as NM
    added, err = NM.fetch_new(force=True)
    flash(f'⚠ {err}' if err else (f'✔ נוספו {added} הודעות חדשות' if added else '✔ אין הודעות חדשות'))
    return redirect(url_for('admin.manager_messages', tab='nedarim'))


@admin_bp.route('/nedarim-commands/unlock', methods=['POST'])
@login_required
def nedarim_commands_unlock():
    from services import nedarim_commands
    nedarim_commands.unlock()
    flash('✔ הפקודות מנדרים פלוס נפתחו')
    return redirect(url_for('admin.manager_messages', tab='nedarim'))


@admin_bp.route('/nedarim-messages/<int:id>/handled', methods=['POST'])
@login_required
def nedarim_message_handled(id):
    from models import NedarimMessage
    m = NedarimMessage.query.get_or_404(id)
    note = _handled_note_from_form()
    if not note:
        flash('⚠ יש לכתוב מה נעשה לפני הסימון "טופל"')
        return redirect(url_for('admin.manager_messages', tab='nedarim'))
    m.is_read = True
    m.handled_note = note
    m.handled_at = datetime.utcnow()
    db.session.commit()
    flash('✔ סומן כטופל')
    return redirect(_safe_back() or url_for('admin.manager_messages', tab='nedarim'))


def _message_tab_counts():
    """כמה חדשים (שלא סומנו "טופל") יש בכל לשונית של הודעות למנהל."""
    from sqlalchemy import or_, and_, func as _f
    from models import GeneralInboxMessage
    phone = ManagerMessage.query.filter(ManagerMessage.status == 'new', or_(
        and_(ManagerMessage.rec_url.isnot(None), ManagerMessage.rec_url != ''),
        ManagerMessage.source != 'ivr')).count()
    inbox = GeneralInboxMessage.query.filter_by(is_read=False).count()
    customers = (db.session.query(_f.count(_f.distinct(CustomerMessage.thread_id)))
                 .filter(CustomerMessage.direction == 'in', CustomerMessage.is_read.is_(False)).scalar() or 0)
    from models import NedarimMessage, InstitutionChatMessage
    nedarim = NedarimMessage.query.filter_by(is_read=False).count()
    insts = (db.session.query(_f.count(_f.distinct(InstitutionChatMessage.institution_id)))
             .filter(InstitutionChatMessage.direction == 'in', InstitutionChatMessage.is_read.is_(False)).scalar() or 0)
    return {'phone': phone, 'inbox': inbox, 'customers': int(customers), 'nedarim': nedarim, 'institutions': int(insts)}


def _institution_chats_overview():
    """התכתבויות עם מוסדות: מוסד, הודעה אחרונה, כמה לא נקראו - ממתינים קודם."""
    from sqlalchemy import func as _f
    from models import InstitutionChatMessage, Institution
    last_ids = dict(db.session.query(InstitutionChatMessage.institution_id, _f.max(InstitutionChatMessage.id))
                    .group_by(InstitutionChatMessage.institution_id).all())
    if not last_ids:
        return []
    unread = dict(db.session.query(InstitutionChatMessage.institution_id, _f.count(InstitutionChatMessage.id))
                  .filter(InstitutionChatMessage.direction == 'in', InstitutionChatMessage.is_read.is_(False))
                  .group_by(InstitutionChatMessage.institution_id).all())
    lasts = {m.institution_id: m for m in InstitutionChatMessage.query.filter(InstitutionChatMessage.id.in_(last_ids.values()))}
    insts = {i.id: i for i in Institution.query.filter(Institution.id.in_(last_ids.keys()))}
    rows = [{'inst': insts[i], 'last': lasts[i], 'unread': unread.get(i, 0)} for i in last_ids if i in insts and i in lasts]
    rows.sort(key=lambda r: (r['unread'] == 0, -(r['last'].id)))
    return rows


@admin_bp.route('/institution-chat/<int:inst_id>', methods=['GET', 'POST'])
@login_required
def institution_chat(inst_id):
    """התכתבות עם מוסד (כמו ווטסאפ). תשובה נשלחת גם במייל למוסד."""
    from models import Institution, InstitutionChatMessage
    from services import institution_chat as ICH
    inst = Institution.query.get_or_404(inst_id)
    if request.method == 'POST':
        body = (request.form.get('body') or '').strip()
        if request.form.get('action') == 'read':
            InstitutionChatMessage.query.filter_by(institution_id=inst.id, direction='in', is_read=False).update(
                {InstitutionChatMessage.is_read: True}, synchronize_session=False)
            db.session.commit()
            flash('✔ סומן כנקרא')
        elif body:
            ICH.add_from_admin(inst, body)
            flash('✔ התשובה נשלחה' + (' - וגם למייל של המוסד' if (inst.notify_email or inst.email) else ''))
        return redirect(url_for('admin.institution_chat', inst_id=inst.id))
    msgs = (InstitutionChatMessage.query.filter_by(institution_id=inst.id)
            .order_by(InstitutionChatMessage.created_at.asc()).all())
    return render_template('admin/institution_chat.html', inst=inst, msgs=[ICH.serialize(m) | {'sender': m.sender} for m in msgs],
                           unread=sum(1 for m in msgs if m.direction == 'in' and not m.is_read))


def _customer_threads_overview():
    """לשונית "הודעות מלקוחות": שיחות שממתינות לטיפול, ורשימת כל הלקוחות שהייתה איתם התכתבות."""
    from sqlalchemy import func as _f
    # שיחות עם הודעה נכנסת שלא טופלה - הודעה אחרונה מכל שיחה
    pending_ids = [r[0] for r in db.session.query(CustomerMessage.thread_id)
                   .filter(CustomerMessage.direction == 'in', CustomerMessage.is_read.is_(False))
                   .distinct().all()]
    pending = []
    if pending_ids:
        for t in ConversationThread.query.filter(ConversationThread.id.in_(pending_ids)).all():
            ins = [m for m in t.messages if m.direction == 'in' and not m.is_read]
            last = max(ins, key=lambda m: m.created_at)
            pending.append({'thread': t, 'customer': Customer.query.get(t.customer_id),
                            'last': last, 'count': len(ins)})
        pending.sort(key=lambda p: p['last'].created_at, reverse=True)
    # כל הלקוחות שהייתה איתם התכתבות
    # 100 לקוחות בכל עמוד (האחרונים קודם)
    PER = 100
    total = db.session.query(_f.count(_f.distinct(CustomerMessage.customer_id))).scalar() or 0
    pages = max(1, (total + PER - 1) // PER)
    page = min(max(1, request.args.get('page', 1, type=int)), pages)
    rows = (db.session.query(CustomerMessage.customer_id,
                             _f.count(CustomerMessage.id),
                             _f.max(CustomerMessage.created_at),
                             _f.count(_f.distinct(CustomerMessage.thread_id)))
            .group_by(CustomerMessage.customer_id)
            .order_by(_f.max(CustomerMessage.created_at).desc()).offset((page - 1) * PER).limit(PER).all())
    custs = {c.id: c for c in Customer.query.filter(Customer.id.in_([r[0] for r in rows])).all()} if rows else {}
    last_notes = {}
    for cid, note, at in (db.session.query(CustomerMessage.customer_id, CustomerMessage.handled_note,
                                           CustomerMessage.handled_at)
                          .filter(CustomerMessage.handled_note.isnot(None),
                                  CustomerMessage.customer_id.in_([r[0] for r in rows] or [0]))
                          .order_by(CustomerMessage.handled_at.asc()).all()):
        last_notes[cid] = (note, at)
    pending_by_cust = {}
    for p in pending:
        pending_by_cust[p['thread'].customer_id] = pending_by_cust.get(p['thread'].customer_id, 0) + 1
    corr = [{'customer': custs.get(r[0]), 'messages': r[1], 'last_at': r[2], 'threads': r[3],
             'note': last_notes.get(r[0]), 'pending': pending_by_cust.get(r[0], 0)}
            for r in rows if custs.get(r[0])]
    return {'pending_threads': pending, 'correspondents': corr, 'page': page, 'pages': pages, 'total': total}


# --- קריין והודעות מערכת (services/narrator.py) ---
@admin_bp.route('/fax-test', methods=['POST'])
@login_required
def fax_test():
    """שליחת פקס בדיקה, והצגת התשובות המדויקות של ימות (העלאה + שליחה)."""
    import json
    from services.transcribe import _build_pdf_for_fax, send_pdf_fax
    number = re.sub(r'\D', '', request.form.get('number') or '')
    if len(number) < 9:
        flash('⚠ יש להקליד מספר פקס תקין')
        return redirect(url_for('admin.settings') + '#fax-test')
    pdf = _build_pdf_for_fax('בדיקת פקס', '0:00',
                             'זהו פקס בדיקה ממערכת התמלול.\nאם הדף הזה הגיע - שליחת הפקסים תקינה.\n'
                             f'נשלח: {datetime.utcnow().strftime("%d/%m/%Y %H:%M")} (UTC)')
    res = send_pdf_fax(number, pdf, filename_hint='fax_test.pdf', return_details=True)
    set_setting('fax_test_last', json.dumps({'number': number, 'at': datetime.utcnow().isoformat(),
                                             'ok': res['ok'], 'campaign_id': res.get('campaign_id')},
                                            ensure_ascii=False))
    set_setting('fax_test_report', '')
    via = 'אקסטרה מובייל (במייל)' if str(res.get('campaign_id') or '').startswith('EXM-') else 'ימות'
    flash(('✔ הפקס נמסר לשליחה דרך ' + via + ' (מזהה ' + str(res.get('campaign_id')) + '). אם הדף מגיע למכשיר - הבעיה נפתרה.')
          if res['ok'] else ('⚠ שליחת הפקס נכשלה: ' + str(res.get('error'))))
    return redirect(url_for('admin.settings', fax_steps=json.dumps(res.get('steps', []), ensure_ascii=False)) + '#fax-test')


@admin_bp.route('/fax-provider', methods=['POST'])
@login_required
def fax_provider_save():
    """בחירת ספק שליחת הפקסים: אקסטרה מובייל במייל (ימות כגיבוי) או ימות בלבד."""
    from services.transcribe import FAX_PROVIDERS
    v = request.form.get('fax_provider', '')
    if v in FAX_PROVIDERS:
        set_setting('fax_provider', v)
        db.session.commit()
        flash('✔ ספק הפקסים נשמר: ' + FAX_PROVIDERS[v])
    return redirect(url_for('admin.settings') + '#fax-test')


@admin_bp.route('/narrator')
@login_required
def narrator():
    from models import NarratorClip
    from services import narrator as N
    clips = (NarratorClip.query.options(*_light(NarratorClip, keep=('text',)))
             .order_by(NarratorClip.created_at.desc()).limit(60).all())
    sel, sel_b64 = None, None
    if (request.args.get('clip') or '').isdigit():
        sel = NarratorClip.query.get(int(request.args['clip']))
        if sel and sel.audio:
            try:
                sel_b64 = N.preview_mp3_b64(sel.audio)
            except Exception as e:
                flash(f'⚠ לא הצלחנו להכין השמעה: {e}')
    from models import SystemMessage
    from services import message_catalog as MC
    try:
        MC.sync()
    except Exception as e:
        db.session.rollback()
        logging.getLogger(__name__).warning(f'message catalog sync failed: {e}')
    catalog = SystemMessage.query.order_by(SystemMessage.num).all()
    return render_template('admin/narrator.html', clips=clips, sel=sel, sel_b64=sel_b64,
                           catalog=catalog, kind_labels=MC.KIND_LABELS,
                           voices=N.VOICES, fixed_voices=N.fixed_voices(), voice=N.current_voice(),
                           speeds=N.SPEEDS, speed=N.current_speed(),
                           num=request.args.get('num') or (f'{sel.msg_num:03d}' if sel else ''))


def _narrator_num(raw):
    raw = (raw or '').strip()
    return int(raw) if raw.isdigit() and 0 < int(raw) < 1000 else None


@admin_bp.route('/narrator/generate', methods=['POST'])
@login_required
def narrator_generate():
    from models import NarratorClip
    from services import narrator as N
    num = _narrator_num(request.form.get('num'))
    text = (request.form.get('text') or '').strip()
    voice = request.form.get('voice') or N.current_voice()
    if num is None:
        flash('⚠ יש להקליד מספר הודעה (1-999), למשל 083')
        return redirect(url_for('admin.narrator'))
    if voice != N.current_voice() and (voice in N.VOICES or N.is_fixed(voice)):
        set_setting('narrator_voice', voice)          # הקול שנבחר נשמר - מעכשיו תמיד הוא
    speed = request.form.get('speed') if request.form.get('speed') in N.SPEEDS else N.current_speed()
    if speed != N.current_speed():
        set_setting('narrator_speed', speed)
    try:
        raw, engine = N.synthesize(text, voice, speed)
        wav, secs = N.prepare(raw, trim=request.form.get('trim') == '1')
    except Exception as e:
        flash(f'⚠ {e}')
        return redirect(url_for('admin.narrator', num=f'{num:03d}'))
    clip = NarratorClip(msg_num=num, text=text,
                        voice=(f'{N.voice_label(voice)} (קבוע)' if engine == 'fixed' else f'{voice} ({"קול יציב" if engine == "chirp" else "Gemini"})'),
                        source='tts', audio=wav, duration=secs)
    db.session.add(clip)
    db.session.commit()
    if engine in ('chirp', 'fixed'):
        flash(f'✔ ההקראה מוכנה ({secs} שניות{", קול קבוע" if engine == "fixed" else ", קול יציב"}) - האזן, ואם טוב: "העלה לימות"')
    else:
        flash(f'✔ ההקראה מוכנה ({secs} שניות) - הופקה ב-Gemini, שהקול שלו משתנה מעט בין הפקות. '
              'לקול זהה בכל פעם יש להפעיל את Cloud Text-to-Speech API בחשבון גוגל (הסבר בראש הדף)')
    return redirect(url_for('admin.narrator', clip=clip.id))


@admin_bp.route('/narrator/transcribe', methods=['POST'])
@login_required
def narrator_transcribe():
    """מחליף קול "קריין אמיתי": ההקלטה של המנהל -> טקסט, שהקריין יקריא (בדף הקריין / בהודעה ללקוח)."""
    from services import narrator as N
    f = request.files.get('audio')
    try:
        text = N.transcribe_for_narrator(f.read() if f else b'', (f.mimetype if f else '') or 'audio/wav')
    except Exception as e:
        logging.getLogger(__name__).warning(f'narrator transcribe: {e}')
        return jsonify({'ok': False, 'error': str(e)[:200]})
    return jsonify({'ok': True, 'text': text})


@admin_bp.route('/narrator/upload-file', methods=['POST'])
@login_required
def narrator_upload_file():
    from models import NarratorClip
    from services import narrator as N
    num = _narrator_num(request.form.get('num'))
    f = request.files.get('audio_file')
    if num is None or not f or not f.filename:
        flash('⚠ יש להקליד מספר הודעה ולבחור קובץ שמע')
        return redirect(url_for('admin.narrator'))
    try:
        wav, secs = N.prepare(f.read(), trim=request.form.get('trim') == '1')
    except Exception as e:
        flash(f'⚠ לא הצלחנו לקרוא את קובץ השמע: {e}')
        return redirect(url_for('admin.narrator', num=f'{num:03d}'))
    clip = NarratorClip(msg_num=num, text=f'קובץ: {f.filename}', source='upload', audio=wav, duration=secs)
    db.session.add(clip)
    db.session.commit()
    flash(f'✔ הקובץ מוכן ({secs} שניות) - האזן, ואם טוב: "העלה לימות"')
    return redirect(url_for('admin.narrator', clip=clip.id))


@admin_bp.route('/narrator/<int:cid>/publish', methods=['POST'])
@login_required
def narrator_publish(cid):
    """מעלה לימות כהודעת מערכת. קודם שומר עותק של ההקלטה הקיימת (לשחזור)."""
    from models import NarratorClip
    from services import narrator as N
    clip = NarratorClip.query.get_or_404(cid)
    try:
        if clip.backup_audio is None:
            clip.backup_audio = N.download_current(clip.msg_num)
        N.upload(clip.msg_num, clip.audio)
        clip.uploaded_at = datetime.utcnow()
        # בדיקה כפולה: מורידים את הקובץ בחזרה מימות - רק אם הוא באמת שם ותקין, ההודעה
        # מסומנת "מוקלטת" (אחרת ה-IVR היה מבקש מימות קובץ שלא קיים)
        if not N.download_current(clip.msg_num):
            db.session.commit()
            flash(f'⚠ ימות אישרו את ההעלאה, אבל הקובץ לא נמצא בבדיקה חוזרת - הודעה {clip.msg_num:03d} '
                  'נשארת בהקראה ממוחשבת. נסה להעלות שוב בעוד דקה.')
            return redirect(url_for('admin.narrator', clip=cid))
        from models import SystemMessage
        sm = SystemMessage.query.get(clip.msg_num)
        if sm is None:
            sm = SystemMessage(num=clip.msg_num, kind='recorded', context='נוספה מהקריין')
            db.session.add(sm)
        sm.recorded = True                      # ה-IVR יעבור מהקראה ממוחשבת להקלטה תוך דקה
        if clip.source == 'tts' and clip.text:
            sm.text = clip.text
        db.session.commit()
        flash(f'✔ הועלה לימות: הודעה {clip.msg_num:03d} הוחלפה' +
              (' (ההקלטה הקודמת נשמרה לשחזור)' if clip.backup_audio else ' (לא הייתה הקלטה קודמת)'))
    except Exception as e:
        db.session.rollback()
        flash(f'⚠ ההעלאה נכשלה: {e}')
    return redirect(url_for('admin.narrator', clip=cid))


@admin_bp.route('/narrator/<int:cid>/restore', methods=['POST'])
@login_required
def narrator_restore(cid):
    from models import NarratorClip
    from services import narrator as N
    clip = NarratorClip.query.get_or_404(cid)
    if not clip.backup_audio:
        flash('⚠ אין גיבוי של הקלטה קודמת להודעה הזו')
        return redirect(url_for('admin.narrator', clip=cid))
    try:
        N.upload(clip.msg_num, clip.backup_audio)
        clip.restored_at = datetime.utcnow()
        db.session.commit()
        flash(f'✔ ההקלטה הקודמת של הודעה {clip.msg_num:03d} הוחזרה לימות')
    except Exception as e:
        flash(f'⚠ השחזור נכשל: {e}')
    return redirect(url_for('admin.narrator', clip=cid))


@admin_bp.route('/narrator/<int:cid>/delete', methods=['POST'])
@login_required
def narrator_delete(cid):
    from models import NarratorClip
    db.session.delete(NarratorClip.query.get_or_404(cid))
    db.session.commit()
    flash('ההקראה נמחקה מהרשימה (מה שכבר הועלה לימות - נשאר בימות)')
    return redirect(url_for('admin.narrator'))


@admin_bp.route('/narrator/catalog/<int:num>', methods=['POST'])
@login_required
def narrator_catalog_save(num):
    """עריכת נוסח ברשימת ההודעות (נשמר אוטומטית בממשק). להודעה בהקראה ממוחשבת -
    השיחות הבאות כבר ישמעו את הנוסח החדש."""
    from models import SystemMessage
    m = SystemMessage.query.get_or_404(num)
    data = request.get_json(silent=True) or request.form
    if 'text' in data:
        m.text = (data.get('text') or '').strip() or m.default_text
    if 'recorded' in data:
        m.recorded = str(data.get('recorded')) in ('1', 'true', 'True')
    db.session.commit()
    return jsonify({'ok': True, 'text': m.text, 'recorded': m.recorded, 'changed': (m.text or '') != (m.default_text or '')})


@admin_bp.route('/narrator/current/<int:num>')
@login_required
def narrator_current(num):
    """השמעת ההקלטה שנמצאת עכשיו בימות - ישר מימות (נטפרי חוסמים שמע מהאתר שלנו)."""
    from urllib.parse import quote
    from routes.recording_proxy import _YEMOT_DOWNLOAD_API_KEY
    from services import narrator as N
    key = _YEMOT_DOWNLOAD_API_KEY
    if not key:
        return 'לא מוגדר מפתח הורדה מוגבל (YEMOT_DOWNLOAD_API_KEY)', 404
    return redirect('https://www.call2all.co.il/ym/api/DownloadFile?token=' + quote(key, safe='') +
                    '&path=' + quote('ivr2:' + N.msg_path(num), safe=''))


@admin_bp.route('/messages/<int:id>/play')
@login_required
def play_manager_message(id):
    import requests as req, io
    msg = ManagerMessage.query.get_or_404(id)
    if not msg.rec_url:
        return jsonify({'error': 'אין הקלטה'}), 404
    # נטפרי חוסמת קובצי שמע שמוגשים מהדומיין שלנו, אבל דומיין ימות פתוח - לכן מפנים
    # את הנגן ישר לימות, עם המפתח המוגבל להורדה בלבד (כמו בהקלטות, routes/recording_proxy.py)
    from routes.recording_proxy import _YEMOT_DOWNLOAD_API_KEY, _with_replaced_token
    if _YEMOT_DOWNLOAD_API_KEY and 'call2all.co.il' in msg.rec_url:
        target = _with_replaced_token(msg.rec_url, _YEMOT_DOWNLOAD_API_KEY)
        if target:
            return redirect(target, code=302)
    try:
        r = req.get(msg.rec_url, timeout=120, stream=False)
        r.raise_for_status()
        return send_file(
            io.BytesIO(r.content),
            mimetype='audio/wav',
            as_attachment=False,
            download_name='message.wav'
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 400
 
@admin_bp.route('/messages/<int:id>/status', methods=['POST'])
@login_required
def update_message_status(id):
    msg = ManagerMessage.query.get_or_404(id)
    msg.status     = request.form.get('status', msg.status)
    msg.admin_note = request.form.get('admin_note', msg.admin_note)
    db.session.commit()
    flash('סטטוס עודכן בהצלחה')
    return_filter = request.form.get('return_filter', '')
    return redirect(url_for('admin.manager_messages', status=return_filter) if return_filter
                     else url_for('admin.manager_messages'))


@admin_bp.route('/messages/<int:id>/set-email', methods=['POST'])
@login_required
def message_set_email(id):
    """בקשה לעדכון מייל (הודעה שהלקוח השאיר בטלפון): הנציג מקליד את המייל ששמע,
    והוא נשמר ללקוח של אותו טלפון (ושיטת השליחה עוברת למייל), וההודעה מסומנת "טופל"."""
    import re
    from services.customer_phones import find_customer_by_phone
    msg = ManagerMessage.query.get_or_404(id)
    back = redirect(url_for('admin.manager_messages', status=request.form.get('return_filter') or None))
    email = (request.form.get('email') or '').strip().lower()
    if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
        flash('כתובת המייל לא תקינה')
        return back
    customer = find_customer_by_phone(msg.phone) if msg.phone else None
    if not customer:
        flash(f'לא נמצא לקוח עם הטלפון {msg.phone}')
        return back
    old = customer.email or ''
    customer.email = email
    customer.delivery_method = 'email'
    msg.status = 'done'
    msg.admin_note = ((msg.admin_note or '') + f'\nהמייל עודכן ל-{email}' + (f' (היה {old})' if old else '')).strip()
    db.session.commit()
    flash(f'✔ המייל של {customer.name or msg.phone} עודכן ל-{email}')
    return back


@admin_bp.route('/messages/<int:id>/delete', methods=['POST'])
@login_required
def delete_manager_message(id):
    msg = ManagerMessage.query.get_or_404(id)
    db.session.delete(msg)
    db.session.commit()
    flash('הפניה נמחקה')
    return_filter = request.form.get('return_filter', '')
    return redirect(url_for('admin.manager_messages', status=return_filter) if return_filter
                     else url_for('admin.manager_messages'))
@admin_bp.route('/messages/debug')
@login_required
def debug_messages():
    from models import ManagerMessage
    msgs = ManagerMessage.query.all()
    return jsonify([{
        'id': m.id,
        'call_id': m.call_id,
        'rec_url': m.rec_url
    } for m in msgs])

@admin_bp.route('/transcribe-compare', methods=['GET', 'POST'])
@login_required
def transcribe_compare():
    """השוואת מנועים: אותה הקלטה ב-v2 וב-v3, זו לצד זו, עם המסלול שנבחר לכל קטע."""
    import os
    import uuid
    from models import TranscribeCompare
    if request.method == 'POST':
        language = request.form.get('language') if request.form.get('language') in ('he', 'yi', 'en') else 'he'
        route = request.form.get('route') if request.form.get('route') in ('torah', 'simple', 'mixed') else None
        rec_url, name, rec_id = None, '', None
        rid = (request.form.get('recording_id') or '').strip()
        f = request.files.get('audio_file')
        if f and f.filename:
            static_dir = os.path.join(os.path.dirname(__file__), '..', 'static', 'fax_tmp')
            os.makedirs(static_dir, exist_ok=True)
            _ext = os.path.splitext(f.filename)[1].lower()
            _ext = _ext if _ext in ('.wav', '.mp3', '.m4a', '.ogg', '.opus', '.flac', '.aac', '.webm', '.mp4') else '.wav'
            fn = f"cmp_{uuid.uuid4().hex}{_ext}"
            f.save(os.path.join(static_dir, fn))
            rec_url = f"{os.environ.get('APP_BASE_URL', '').rstrip('/')}/static/fax_tmp/{fn}"
            name = f.filename[:200]
        elif (request.form.get('link') or '').strip():
            from services import portal_media as PM
            link = request.form.get('link').strip()
            if not PM.link_kind(link):
                flash(PM.LINK_HELP)
                return redirect(url_for('admin.transcribe_compare'))
            rec_url, name = 'link:' + link, PM.link_name(link)       # ההורדה עצמה - ברקע (_run_compare)
        elif rid.isdigit():
            rec = Recording.query.get(int(rid))
            if rec and rec.rec_url:
                rec_url, name, rec_id = rec.rec_url, f'הקלטה #{rec.id}' + (f' - {rec.source_filename}' if rec.source_filename else ''), rec.id
        if not rec_url:
            flash('יש להעלות קובץ או לכתוב מספר הקלטה קיימת')
            return redirect(url_for('admin.transcribe_compare'))
        opts = {'model': request.form.get('model') if request.form.get('model') in ('flash', 'think', 'flash36', 'pro') else 'flash',
                'slow': request.form.get('slow') == '1', 'clean': request.form.get('clean') == '1',
                'brief': request.form.get('brief') == '1', 'alef': request.form.get('run_alef') == '1',
                'stamps': request.form.get('stamps') == '1', 'google': request.form.get('google') == '1',
                'auto_analyze': request.form.get('auto_analyze') == '1'}
        job = TranscribeCompare(name=name, rec_url=rec_url, language=language, route=route, status='running',
                                options=opts, recording_id=rec_id, alef_text=_alef_text_from_request())
        db.session.add(job)
        db.session.commit()
        if opts['alef'] and not job.alef_text:
            job.alef_status = 'running'
            db.session.commit()
            if not job.rec_url.startswith('link:'):          # קישור: אלף בוט מתחיל אחרי ההורדה
                threading.Thread(target=_run_compare_alef, args=(job.id,), daemon=True).start()
        threading.Thread(target=_run_compare, args=(job.id,), daemon=True).start()
        return redirect(url_for('admin.transcribe_compare_view', job_id=job.id))
    jobs = TranscribeCompare.query.order_by(TranscribeCompare.id.desc()).limit(20).all()
    return render_template('admin/transcribe_compare.html', jobs=jobs, job=None)


@admin_bp.route('/transcribe-compare/<int:job_id>')
@login_required
def transcribe_compare_view(job_id):
    from models import TranscribeCompare
    job = TranscribeCompare.query.get_or_404(job_id)
    if request.args.get('state') == '1':
        return jsonify({'status': job.status, 'v2': bool(job.v2_text), 'v3': bool(job.v3_text),
                        'analysis': job.analysis_status or '', 'alef': job.alef_status or ''})
    jobs = TranscribeCompare.query.order_by(TranscribeCompare.id.desc()).limit(20).all()
    return render_template('admin/transcribe_compare.html', jobs=jobs, job=job)


def _alef_text_from_request():
    """התמלול של אלף בוט: הדבקה בתיבה או קובץ txt/srt. srt - בלי מספרים וזמנים."""
    txt = (request.form.get('alef_text') or '').strip()
    f = request.files.get('alef_file')
    if not txt and f and f.filename:
        raw = f.read(3 * 1024 * 1024)
        for enc in ('utf-8-sig', 'cp1255', 'utf-16'):
            try:
                txt = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
    if not txt:
        return None
    lines = []
    for ln in txt.replace('\r', '').split('\n'):
        if re.fullmatch(r'\s*\d+\s*', ln) or re.fullmatch(r'\s*[\d:,.]+\s*-->\s*[\d:,.]+\s*', ln):
            continue                                          # srt: מספר כתובית / שורת זמנים
        lines.append(re.sub(r'^\s*\[?\d{1,2}:\d{2}(:\d{2})?([.,]\d+)?\]?\s*[-–]?\s*', '', ln))
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()[:200000] or None


@admin_bp.route('/transcribe-compare/<int:job_id>/alef', methods=['POST'])
@login_required
def transcribe_compare_alef(job_id):
    from models import TranscribeCompare
    job = TranscribeCompare.query.get_or_404(job_id)
    job.alef_text = _alef_text_from_request()
    db.session.commit()
    flash('✔ התמלול של אלף בוט נשמר' if job.alef_text else 'התמלול של אלף בוט הוסר')
    return redirect(url_for('admin.transcribe_compare_view', job_id=job_id))


@admin_bp.route('/transcribe-compare/<int:job_id>/analyze', methods=['POST'])
@login_required
def transcribe_compare_analyze(job_id):
    from models import TranscribeCompare
    job = TranscribeCompare.query.get_or_404(job_id)
    if job.status == 'running' or job.analysis_status == 'running' or job.alef_status == 'running':
        flash('עוד רץ - אפשר לנתח כשההשוואה מסתיימת')
    else:
        job.analysis_status = 'running'
        db.session.commit()
        threading.Thread(target=_run_compare_analysis, args=(job.id,), daemon=True).start()
    return redirect(url_for('admin.transcribe_compare_view', job_id=job_id) + '#analysis')


def _run_compare_analysis(job_id):
    from app import app as _app
    with _app.app_context():
        from models import TranscribeCompare
        from services import transcribe_v3 as TV3
        from services import audio_prep
        from google import genai
        from google.genai import types as gtypes
        job = TranscribeCompare.query.get(job_id)
        src = None
        try:
            try:
                src = audio_prep.open_source(job.rec_url)
            except Exception as e:
                log.warning(f'compare analysis: no audio ({e})')
            brief = next((r.get('briefing') for r in (job.report or []) if isinstance(r, dict) and r.get('briefing')), None)
            client = genai.Client(api_key=os.environ.get('GOOGLE_API_KEY'))
            res = TV3.analyze(client, gtypes, src[0] if src else None,
                              {'v2': job.v2_text, 'v3': job.v3_text, 'google': job.g_text, 'alef': job.alef_text}, brief)
            job = TranscribeCompare.query.get(job_id)
            job.analysis, job.analysis_status = res, 'done'
        except Exception as e:
            log.exception('compare analysis failed')
            db.session.rollback()
            job = TranscribeCompare.query.get(job_id)
            job.analysis, job.analysis_status = {'error': f'{type(e).__name__}: {e}'[:500]}, 'error'
        finally:
            if src and src[1]:
                try:
                    os.remove(src[0])
                except OSError:
                    pass
        db.session.commit()


def compare_bundle(job, limit=None):
    """כל נתוני ההשוואה כטקסט אחד (אותו תוכן כמו "העתק הכל ל-Claude")."""
    import json as _j

    def cut(t):
        t = t or ''
        return t if not limit or len(t) <= limit else t[:limit] + f'\n[... קוצר - {len(t)} תווים בסך הכל]'
    L = [f'### השוואת תמלול #{job.id} - {job.name or ""}',
         f'שפה: {job.language} | מסלול כפוי: {job.route or "אוטומטי"} | אפשרויות v3: {_j.dumps(job.options or {}, ensure_ascii=False)}',
         f'זמן: v2 {job.v2_seconds or "?"} שנ׳, v3 {job.v3_seconds or "?"} שנ׳'
         f'{" , Google " + str(job.g_seconds or "?") + " שנ׳" if job.g_text is not None else ""} | סטטוס: {job.status}'
         f' | אלף בוט: {job.alef_status or ("הודבק" if job.alef_text else "אין")}', '']
    for r in job.report or []:
        if not isinstance(r, dict):
            continue
        if r.get('vad'):
            v = r['vad']
            L.append(f"זיהוי דיבור: {v.get('speech')} שנ׳ דיבור מתוך {v.get('total')}, {v.get('chunks')} חלקים")
        elif r.get('briefing'):
            L += ['## תדריך', _j.dumps(r['briefing'], ensure_ascii=False, indent=1),
                  'מקורות שנמצאו בספריא: ' + ' | '.join(r.get('brief_sources') or []), '']
        elif r.get('chunk'):
            L.append(f"קטע {r['chunk']}: מסלול={r.get('route')}{' (לפי התדריך)' if r.get('by_brief') else ''} "
                     f"מודל={r.get('model') or ''}{' +מואט' if r.get('slow') else ''}"
                     f"{' נפל ל-Flash: ' + (r.get('error') or '') if r.get('fallback') else ''} "
                     f"מקורות={' | '.join(r.get('refs') or [])} תוקן={'כן' if r.get('fixed') else 'לא'} "
                     f"תווים={r.get('chars', '')}{' (חולק מחדש)' if r.get('resplit') else ''} זמן={r.get('seconds')}")
    if job.analysis:
        L += ['', '## ניתוח אוטומטי', _j.dumps(job.analysis, ensure_ascii=False, indent=1)]
    L += ['', '## תמלול v2', cut(job.v2_text), '', '## תמלול v3', cut(job.v3_text)]
    if job.g_text is not None:
        L += ['', '## תמלול מנוע Google (gemini-3.5-transcribe, בלי מילון)', cut(job.g_text)]
    if job.alef_text:
        L += ['', '## תמלול אלף בוט', cut(job.alef_text)]
    L += ['', '---', 'תעבור על כל זה ותחליט: מה הבעיות, איפה כל מנוע יותר נכון, ומה לשפר במנוע שלנו.']
    return '\n'.join(L)


@admin_bp.route('/transcribe-compare/<int:job_id>/email', methods=['POST'])
@login_required
def transcribe_compare_email(job_id):
    """שולח את כל נתוני ההשוואה למייל של המנהל - טקסט בגוף המייל וקובץ txt מצורף (להעתקה ל-Claude)."""
    import base64
    from html import escape as _esc
    from models import TranscribeCompare
    from services import admin_tasks as AT
    job = TranscribeCompare.query.get_or_404(job_id)
    to = (request.form.get('to') or '').strip() or AT.report_email()
    back = request.form.get('back') or url_for('admin.transcribe_compare')
    if not to:
        flash('אין כתובת מייל למנהל (ADMIN_GOOGLE_EMAILS או כתובת דוח המשימות)')
        return redirect(back)
    full = compare_bundle(job)
    try:
        import sendgrid
        from sendgrid.helpers.mail import Mail, Attachment, FileContent, FileName, FileType, Disposition, Email
        body = compare_bundle(job, limit=12000)
        html = ('<div dir="rtl" style="font-family:Arial,sans-serif;font-size:14px">'
                '<p>כל נתוני ההשוואה מצורפים גם כקובץ טקסט - אפשר להעתיק אותו כמו שהוא לשיחה עם Claude.</p>'
                f'<pre style="white-space:pre-wrap;font-family:Arial,sans-serif">{_esc(body)}</pre></div>')
        msg = Mail(from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
                   to_emails=to, subject=f'השוואת תמלול #{job.id} - {job.name or ""}'[:150], html_content=html)
        msg.attachment = Attachment(FileContent(base64.b64encode(full.encode('utf-8')).decode()),
                                    FileName(f'compare_{job.id}.txt'), FileType('text/plain'), Disposition('attachment'))
        sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY')).send(msg)
        flash(f'✔ ההשוואה #{job.id} נשלחה ל-{to}')
    except Exception as e:
        log.exception('compare email failed')
        flash(f'השליחה נכשלה: {e}')
    return redirect(back)


@admin_bp.route('/transcribe-compare/<int:job_id>/audio')
@login_required
def transcribe_compare_audio(job_id):
    """הנגן בדף ההשוואה: הקלטה קיימת - כמו בכרטיס ההקלטה; קובץ שהועלה - העותק בימות (נטפרי חוסמת שמע מהאתר)."""
    from models import TranscribeCompare
    from services import portal_media as PM
    job = TranscribeCompare.query.get_or_404(job_id)
    if job.recording_id:
        return redirect(url_for('admin.recording_listen', id=job.recording_id))
    url = PM.play_url_for_path(job.play_path) if job.play_path else None
    if not url:
        return 'השמע עוד לא מוכן', 404
    return redirect(url, code=302)


@admin_bp.route('/transcribe-compare/<int:job_id>/audio-chunk/<int:n>')
@login_required
def transcribe_compare_audio_chunk(job_id, n):
    """קפיצה בנגן של כלי ההשוואה (מראי מקום): ימות לא מאפשרים לקפוץ באמצע קובץ שמנגנים ישר משם,
    אז הדפדפן מושך את ההקלטה בחתיכות JSON (עוברות נטפרי) ומנגן מעותק מקומי - כמו באזור האישי."""
    import base64
    from models import TranscribeCompare
    from services import portal_media as PM
    from routes import institution_portal as IP
    job = TranscribeCompare.query.get_or_404(job_id)
    target = local = None
    if job.recording_id:
        rec = Recording.query.get(job.recording_id)
        if rec and '/api/recordings-email/' in (rec.rec_url or ''):
            ok, _why = _recording_source_available(rec)
            if ok:
                from routes.email_inbound import RECORDINGS_EMAIL_DIR
                local = os.path.join(os.path.abspath(RECORDINGS_EMAIL_DIR), rec.rec_url.rsplit('/', 1)[-1])
        elif rec:
            from routes.recording_proxy import _best_yemot_url
            target = _best_yemot_url(rec)
    elif job.play_path:
        target = PM.play_url_for_path(job.play_path)
    path = IP.cache_mp3(f'cmp{job.id}', target, local) if (target or local) else None
    if not path:
        return jsonify({'error': 'השמע לא זמין כרגע'}), 404
    size = os.path.getsize(path)
    total = max(1, -(-size // IP.AUDIO_CHUNK))
    if n < 0 or n >= total:
        return jsonify({'error': 'אין חתיכה כזו'}), 404
    with open(path, 'rb') as fh:
        fh.seek(n * IP.AUDIO_CHUNK)
        data = fh.read(IP.AUDIO_CHUNK)
    resp = jsonify({'b64': base64.b64encode(data).decode(), 'n': n, 'total': total, 'mime': 'audio/mpeg'})
    resp.headers['Cache-Control'] = 'private, max-age=3600'
    return resp


def _run_compare(job_id):
    import time as _t
    from app import app as _app
    with _app.app_context():
        from models import TranscribeCompare
        from services.transcribe import _gemini_from_url
        from services import transcribe_v3 as TV3
        job = TranscribeCompare.query.get(job_id)
        if (job.rec_url or '').startswith('link:'):          # יוטיוב / קול הלשון / Drive / ג'מבו
            from services import portal_media as PM
            try:
                static_dir = os.path.join(os.path.dirname(__file__), '..', 'static', 'fax_tmp')
                path, real = PM.fetch_link(job.rec_url[5:], static_dir)
                job.rec_url = f"{os.environ.get('APP_BASE_URL', '').rstrip('/')}/static/fax_tmp/{os.path.basename(path)}"
                job.name = f'{job.name} - {real}'[:200]
                db.session.commit()
            except Exception as e:
                job.status, job.error = 'error', f'הורדת הקישור נכשלה: {e}'[:500]
                if job.alef_status == 'running':
                    job.alef_status = 'error'
                db.session.commit()
                return
            if job.alef_status == 'running':
                threading.Thread(target=_run_compare_alef, args=(job.id,), daemon=True).start()
        if not job.recording_id and '/static/fax_tmp/' in (job.rec_url or ''):
            try:                                   # עותק לנגן בימות
                from services import portal_media as PM
                local = os.path.join(os.path.dirname(__file__), '..', 'static', 'fax_tmp', job.rec_url.rsplit('/', 1)[-1])
                job.play_path = PM.push_to_yemot(local, f'cmp{job.id}_{os.urandom(4).hex()}')
                db.session.commit()
            except Exception as e:
                log.warning(f'compare audio upload: {e}')
                db.session.rollback()
                job = TranscribeCompare.query.get(job_id)
        try:
            from services import transcribe_v2 as _TV2
            for eng in ('v2', 'v3') + (('transcribe',) if (job.options or {}).get('google') else ()):
                report = []
                tok = TV3.engine_override.set(eng)
                tok2 = TV3.options_override.set(job.options or {})
                # מנוע Google בהשוואה: בלי מילון מונחים, ובלי מעבר שקט ל-v2 כשהוא נכשל
                tok3 = _TV2.dedicated_vocab.set(False)
                tok4 = _TV2.dedicated_strict.set(True)
                t0 = _t.time()
                try:
                    with TV3.route_context(job.route, report=report):
                        text, _d, _v = _gemini_from_url(job.rec_url, job.language, 'he')
                finally:
                    TV3.engine_override.reset(tok)
                    TV3.options_override.reset(tok2)
                    _TV2.dedicated_vocab.reset(tok3)
                    _TV2.dedicated_strict.reset(tok4)
                job = TranscribeCompare.query.get(job_id)
                if eng == 'v2':
                    job.v2_text, job.v2_seconds = text or '', round(_t.time() - t0, 1)
                elif eng == 'transcribe':
                    job.g_text, job.g_seconds = text or '', round(_t.time() - t0, 1)
                else:
                    job.v3_text, job.v3_seconds, job.report = text or '', round(_t.time() - t0, 1), report
                db.session.commit()
            job.status = 'done'
        except Exception as e:
            log.exception('transcribe compare failed')
            db.session.rollback()
            job = TranscribeCompare.query.get(job_id)
            job.status, job.error = 'error', str(e)[:500]
        db.session.commit()
        _maybe_auto_analyze(job_id)


def _run_compare_alef(job_id):
    """אותה הקלטה באלף בוט (דרך ה-API שלנו, מסלול standard עם אותה הנחיה כמו בתמלול המקצועי)."""
    from app import app as _app
    with _app.app_context():
        from models import TranscribeCompare
        from services.transcribe import alefbot_transcribe_wait
        job = TranscribeCompare.query.get(job_id)
        try:
            text, _d = alefbot_transcribe_wait(job.rec_url, f'cmp{job_id}', translate_to_hebrew=(job.language == 'yi'),
                                               max_minutes=60)
            job = TranscribeCompare.query.get(job_id)
            job.alef_text = text or job.alef_text
            job.alef_status = 'done' if text else 'error'
        except Exception as e:
            log.exception('compare alef failed')
            db.session.rollback()
            job = TranscribeCompare.query.get(job_id)
            job.alef_status = 'error'
        db.session.commit()
        _maybe_auto_analyze(job_id)


def _maybe_auto_analyze(job_id):
    """ניתוח אוטומטי כשהכל הסתיים (v2+v3, ואלף בוט אם רץ). מי שמסיים אחרון מפעיל - פעם אחת בלבד."""
    from models import TranscribeCompare
    try:
        db.session.expire_all()
        job = TranscribeCompare.query.get(job_id)
        if not job or not (job.options or {}).get('auto_analyze') or job.status != 'done' or job.alef_status == 'running':
            return
        res = db.session.execute(db.text("UPDATE transcribe_compares SET analysis_status = 'running' "
                                         "WHERE id = :i AND analysis_status IS NULL"), {'i': job_id})
        db.session.commit()
        if res.rowcount == 1:
            _run_compare_analysis(job_id)
    except Exception as e:
        log.warning(f'auto analyze {job_id}: {e}')
        db.session.rollback()


@admin_bp.route('/test-transcribe', methods=['GET', 'POST'])
@login_required
def test_transcribe():
    if request.method == 'POST':
        import os, uuid, tempfile
        from services.transcribe import _gemini_from_url, finalize_alefbot_recording, _send_email, _send_fax

        file = request.files.get('audio_file')
        tier = request.form.get('tier', 'gemini')
        language = request.form.get('language', 'he')
        output_language = request.form.get('output_language', 'he')
        send_method = request.form.get('send_method', 'email')
        send_to = request.form.get('send_to', '')
        customer_id = request.form.get('customer_id', '')

        if not file:
            flash('יש להעלות קובץ')
            return redirect(url_for('admin.test_transcribe'))

        # שמור קובץ זמנית
        tmp = tempfile.NamedTemporaryFile(suffix='.wav', delete=False)
        file.save(tmp.name)
        tmp.close()

        # בנה URL זמני מה-static
        import shutil
        static_dir = os.path.join(os.path.dirname(__file__), '..', 'static', 'fax_tmp')
        os.makedirs(static_dir, exist_ok=True)
        filename = f"test_{uuid.uuid4().hex}.wav"
        dest_path = os.path.join(static_dir, filename)
        shutil.copy(tmp.name, dest_path)
        os.remove(tmp.name)

        base_url = os.environ.get('APP_BASE_URL', '').rstrip('/')
        rec_url = f"{base_url}/static/fax_tmp/{filename}"

        customer = Customer.query.get(int(customer_id)) if customer_id and customer_id.isdigit() else None
        if customer and not send_to:
            send_to = customer.email if send_method == 'email' else customer.fax

        try:
            transcript_variants = None  # רשימת (כותרת, טקסט) להשוואה בתבנית, לטיירים נסיוניים
            if tier == 'gemini':
                transcript, duration, _ = _gemini_from_url(rec_url, language, output_language)
            elif tier == 'gemini_pro_solo':
                # נסיוני - פעימה אחת בלבד עם Gemini 3.1 Pro + פרומפט הגייה אשכנזית-חסידית
                from services.transcribe import _gemini_pro_solo
                transcript, duration = _gemini_pro_solo(rec_url, language, output_language)
            elif tier == 'gemini_review':
                # נסיוני - תמלול מקצועי מבוסס Gemini עם מעבר תיקון שני (במקום אלף בוט)
                from services.transcribe import _gemini_review_pass
                transcript, duration, transcript_raw_first_pass = _gemini_review_pass(rec_url, language, output_language)
                if transcript_raw_first_pass:
                    transcript_variants = [
                        ('לפני תיקון (תמלול ראשוני)', transcript_raw_first_pass),
                        ('אחרי תיקון (גרסה סופית)', transcript),
                    ]
            elif tier == 'gemini_dual_flash':
                # נסיוני - שני תמלולים עצמאיים + מיזוג ע"י Flash (במקום אלף בוט)
                from services.transcribe import _gemini_dual_transcribe_and_merge
                transcript, duration, transcript_a, transcript_b = _gemini_dual_transcribe_and_merge(
                    rec_url, language, output_language, merge_model='gemini-3.5-flash')
                if transcript_a:
                    variants = [('תמלול א\' (עצמאי)', transcript_a)]
                    if transcript_b:
                        variants.append(('תמלול ב\' (עצמאי)', transcript_b))
                    variants.append(('אחרי מיזוג - Flash (גרסה סופית)', transcript))
                    transcript_variants = variants
            elif tier == 'gemini_dual_pro':
                # נסיוני - שני תמלולים עצמאיים + מיזוג ע"י Pro (במקום אלף בוט)
                from services.transcribe import _gemini_dual_transcribe_and_merge
                transcript, duration, transcript_a, transcript_b = _gemini_dual_transcribe_and_merge(
                    rec_url, language, output_language, merge_model='gemini-3.1-pro-preview')
                if transcript_a:
                    variants = [('תמלול א\' (עצמאי)', transcript_a)]
                    if transcript_b:
                        variants.append(('תמלול ב\' (עצמאי)', transcript_b))
                    variants.append(('אחרי מיזוג - Pro (גרסה סופית)', transcript))
                    transcript_variants = variants
            else:
                # AlefBot — שלח ישירות
                from services.transcribe import _alefbot_submit
                job_id, duration = _alefbot_submit(rec_url, f"test_{uuid.uuid4().hex[:8]}")
                from services.transcribe import ALEF_NO_SPEECH
                if job_id == ALEF_NO_SPEECH:
                    flash('לא נמצא דיבור בקובץ - לא נשלח לאלף בוט')
                else:
                    flash(f'אלף בוט קיבל את הקובץ — job_id: {job_id}. התמלול יגיע ב-webhook.')
                return redirect(url_for('admin.test_transcribe'))

            if not transcript:
                flash('התמלול נכשל')
                return redirect(url_for('admin.test_transcribe'))

            if send_to and customer:
                if send_method == 'email':
                    _send_email(send_to, transcript, customer, rec_url, duration)
                    flash(f'תמלול נשלח למייל: {send_to}')
                else:
                    _send_fax(send_to, transcript, customer, duration)
                    flash(f'תמלול נשלח לפקס: {send_to}')
            else:
                flash('התמלול הושלם — לא נשלח (לא הוזן לקוח/כתובת)')

            return render_template('admin/test_transcribe.html',
                transcript=transcript,
                duration=duration,
                transcript_variants=transcript_variants,
                customers=Customer.query.order_by(Customer.name).all()
            )

        except Exception as e:
            flash(f'שגיאה: {e}')
            return redirect(url_for('admin.test_transcribe'))

    customers = Customer.query.order_by(Customer.name).all()
    return render_template('admin/test_transcribe.html', transcript=None, transcript_variants=None, customers=customers)
@admin_bp.route('/messages/bulk-status', methods=['POST'])
@login_required
def bulk_update_status():
    data = request.json
    ids = data.get('ids', [])
    status = data.get('status', '')
    for msg_id in ids:
        msg = ManagerMessage.query.get(int(msg_id))
        if msg:
            msg.status = status
    db.session.commit()
    return jsonify({'ok': True})

@admin_bp.route('/messages/bulk-delete', methods=['POST'])
@login_required
def bulk_delete_messages():
    data = request.json
    ids = data.get('ids', [])
    for msg_id in ids:
        msg = ManagerMessage.query.get(int(msg_id))
        if msg:
            db.session.delete(msg)
    db.session.commit()
    return jsonify({'ok': True})


@admin_bp.route('/customers/bulk-action', methods=['POST'])
@login_required
def bulk_customer_action():
    """ניהול לקוחות מרובים — הוספת כסף, אחוזים, סינון"""
    action = request.form.get('action')
    customer_ids = request.form.getlist('customer_ids')

    if not customer_ids:
        flash('לא נבחרו לקוחות')
        return redirect(url_for('admin.customers'))

    customers = Customer.query.filter(Customer.id.in_(customer_ids)).all()

    if action == 'add_amount':
        amount = float(request.form.get('amount', 0) or 0)
        if amount <= 0:
            flash('סכום לא תקין')
            return redirect(url_for('admin.customers'))
        for c in customers:
            c.balance = round(c.balance + amount, 2)
            txn = Transaction(
                customer_id=c.id,
                amount=amount,
                type='credit',
                description=f'זיכוי ידני מנהל — {amount}₪'
            )
            db.session.add(txn)
        db.session.commit()
        for _c in customers:
            try:
                from routes.dictate import trigger_pending_manuscripts
                trigger_pending_manuscripts(customer_id=_c.id)
            except Exception:
                pass
        flash(f'נוסף ₪{amount} ל-{len(customers)} לקוחות')

    elif action == 'add_percent':
        percent = float(request.form.get('percent', 0) or 0)
        if percent <= 0:
            flash('אחוז לא תקין')
            return redirect(url_for('admin.customers'))
        for c in customers:
            bonus = round(c.balance * percent / 100, 2)
            c.balance = round(c.balance + bonus, 2)
            txn = Transaction(
                customer_id=c.id,
                amount=bonus,
                type='credit',
                description=f'זיכוי {percent}% מנהל — {bonus}₪'
            )
            db.session.add(txn)
        db.session.commit()
        for _c in customers:
            try:
                from routes.dictate import trigger_pending_manuscripts
                trigger_pending_manuscripts(customer_id=_c.id)
            except Exception:
                pass
        flash(f'נוסף {percent}% ל-{len(customers)} לקוחות')

    elif action == 'delete':
        from services.customer_delete import delete_customer as _purge_customer
        count = len(customers)
        for cid in [c.id for c in customers]:
            _purge_customer(Customer.query.get(cid))
        db.session.commit()
        flash(f'{count} לקוחות נמחקו בהצלחה')

    return redirect(url_for('admin.customers'))


@admin_bp.route('/customers-filter')
@login_required
def customers_filter():
    """סינון לקוחות לפי פעילות"""
    from datetime import timedelta
    filter_type = request.args.get('filter', '')
    search = request.args.get('q', '')
    page = request.args.get('page', 1, type=int)

    query = Customer.query

    if filter_type == 'inactive_month':
        one_month_ago = datetime.utcnow() - timedelta(days=30)
        active_ids = db.session.query(Recording.customer_id).filter(
            Recording.created_at >= one_month_ago
        ).subquery()
        query = query.filter(~Customer.id.in_(active_ids))
    elif filter_type == 'inactive_year':
        one_year_ago = datetime.utcnow() - timedelta(days=365)
        active_ids = db.session.query(Recording.customer_id).filter(
            Recording.created_at >= one_year_ago
        ).subquery()
        query = query.filter(~Customer.id.in_(active_ids))

    if search:
        from models import CustomerPhone
        _extra_ids = db.session.query(CustomerPhone.customer_id).filter(
            CustomerPhone.phone.contains(search) | CustomerPhone.email.contains(search))
        query = query.filter(
            Customer.phone.contains(search) |
            Customer.name.contains(search) |
            Customer.email.contains(search) |
            Customer.id.in_(_extra_ids)
        )

    customers = query.order_by(Customer.created_at.desc()).paginate(page=page, per_page=50)

    customer_ids = [c.id for c in customers.items]
    counts = dict(
        db.session.query(Recording.customer_id, func.count(Recording.id))
        .filter(Recording.customer_id.in_(customer_ids))
        .group_by(Recording.customer_id)
        .all()
    ) if customer_ids else {}
    recording_counts = {cid: counts.get(cid, 0) for cid in customer_ids}

    return render_template('admin/customers.html',
        customers=customers,
        search=search,
        active_filter=filter_type,
        recording_counts=recording_counts
    )


@admin_bp.route('/ocr')
@login_required
def ocr_list():
    from models import OcrResult
    page = request.args.get('page', 1, type=int)
    search = request.args.get('q', '')

    from sqlalchemy.orm import joinedload
    query = OcrResult.query.options(*_light(OcrResult), joinedload(OcrResult.customer)).order_by(OcrResult.created_at.desc())
    if search:
        query = query.join(Customer).filter(
            Customer.phone.contains(search) | OcrResult.original_filename.contains(search)
        )

    ocr_results = query.paginate(page=page, per_page=20)
    return render_template('admin/ocr_list.html', ocr_results=ocr_results, search=search)


@admin_bp.route('/ocr/bulk-delete', methods=['POST'])
@login_required
def bulk_delete_ocr():
    from models import OcrResult
    ocr_ids = request.form.getlist('ocr_ids')
    if not ocr_ids:
        flash('לא נבחרו תוצאות OCR')
    else:
        items = OcrResult.query.filter(OcrResult.id.in_(ocr_ids)).all()
        count = len(items)
        for item in items:
            try:
                if item.original_file_path and os.path.exists(item.original_file_path):
                    os.remove(item.original_file_path)
            except Exception:
                pass
            db.session.delete(item)
        db.session.commit()
        flash(f'{count} תוצאות OCR נמחקו בהצלחה')
    next_url = request.form.get('next') or url_for('admin.ocr_list')
    return redirect(next_url)


@admin_bp.route('/ocr/<int:ocr_id>')
@login_required
def ocr_detail(ocr_id):
    from models import OcrResult
    ocr = OcrResult.query.get_or_404(ocr_id)
    return render_template('admin/ocr_detail.html', ocr=ocr)


@admin_bp.route('/ocr/<int:ocr_id>/text')
@login_required
def ocr_text(ocr_id):
    """הטקסט שזוהה - נטען רק בלחיצה בדף התוצאה (לא חלק מה-HTML של הדף - נטפרי)."""
    from models import OcrResult
    ocr = OcrResult.query.get_or_404(ocr_id)
    resp = jsonify({'text': ocr.ocr_text or ''})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@admin_bp.route('/ocr/bulk-send', methods=['POST'])
@login_required
def ocr_bulk_send():
    """שליחה חוזרת של תוצאות זיהוי כתב יד מסומנות - במייל או בפקס, בלי חיוב.
    אם לא הוזנה כתובת - כל תוצאה נשלחת למייל / לפקס הרשום של הלקוח שלה."""
    from models import OcrResult
    from services.document_history import _do_send
    back = (request.form.get('next') or '').strip()
    if not re.fullmatch(r'/admin/[\w\-/?=&#.%]*', back):
        back = url_for('admin.ocr_list')
    ids = [int(x) for x in request.form.getlist('ocr_ids') if str(x).isdigit()]
    via = 'fax' if request.form.get('send_method') == 'fax' else 'email'
    to_all = (request.form.get('send_to') or '').strip()
    if not ids:
        flash('לא נבחרו תוצאות')
        return redirect(back)
    sent, errs = 0, []
    for o in OcrResult.query.filter(OcrResult.id.in_(ids)).order_by(OcrResult.created_at).all():
        c = o.customer
        to = to_all or ((c.fax if via == 'fax' else c.email) if c else '') or ''
        label = f'{c.phone if c else ""} · {o.original_filename or o.id}'
        if o.status != 'completed' or not o.ocr_text:
            errs.append(f'{label}: אין טקסט מזוהה')
            continue
        if not to:
            errs.append(f'{label}: ללקוח אין {"מספר פקס" if via == "fax" else "כתובת מייל"}')
            continue
        if via == 'email' and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', to):
            errs.append(f'{label}: כתובת מייל לא תקינה ({to})')
            continue
        try:
            if via == 'email':
                from routes.email_inbound import _send_ocr_result_email
                ok, err = bool(_send_ocr_result_email(to, o.original_filename or 'כתב יד', o.ocr_text,
                                                      o.char_count or 0, o.cost or 0)), 'השליחה נכשלה'
            else:
                ok, err = _do_send(c, 'ocr', o, 'fax', to)
        except Exception as e:
            ok, err = False, f'{type(e).__name__}: {str(e)[:120]}'
        if ok:
            sent += 1
        else:
            errs.append(f'{label}: {err or "השליחה נכשלה"}')
    kind = 'בפקס' if via == 'fax' else 'במייל'
    flash(f'✔ נשלחו {sent} תוצאות {kind}' + (f' · {len(errs)} לא נשלחו' if errs else ''))
    for e in errs[:8]:
        flash(f'⚠ {e}')
    return redirect(back)


@admin_bp.route('/ocr/<int:ocr_id>/file')
@login_required
def ocr_file(ocr_id):
    from models import OcrResult
    import os
    ocr = OcrResult.query.get_or_404(ocr_id)
    if not ocr.original_file_path or not os.path.exists(ocr.original_file_path):
        return "הקובץ אינו זמין", 404
    return send_file(ocr.original_file_path, as_attachment=False,
                     download_name=ocr.original_filename)


def _il_day_range_to_utc(start_str, end_str):
    """ממיר טווח תאריכים (YYYY-MM-DD, לפי שעון ישראל) לטווח UTC [start, end)
    להשוואה מול started_at שנשמר ב-UTC. מטפל אוטומטית בשעון קיץ/חורף."""
    from zoneinfo import ZoneInfo
    from datetime import timezone as _timezone
    il_tz = ZoneInfo('Asia/Jerusalem')
    start_local = datetime.strptime(start_str, '%Y-%m-%d').replace(tzinfo=il_tz)
    end_local = (datetime.strptime(end_str, '%Y-%m-%d') + timedelta(days=1)).replace(tzinfo=il_tz)
    start_utc = start_local.astimezone(_timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(_timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc


@admin_bp.route('/calls-report')
@login_required
def calls_report():
    """דוח שיחות: סיכומים מתחילת הפעילות, לפי חודש, ולטווח נבחר - לפי יום, לפי שעה, מתקשרים מובילים.
    הכל לפי שעון ישראל. כברירת מחדל בלי השיחות של המנהל (בדיקות), עם אפשרות לכלול."""
    from zoneinfo import ZoneInfo
    from sqlalchemy import text as _t
    from services.customer_auth import ADMIN_PHONE
    il_now = datetime.now(ZoneInfo('Asia/Jerusalem'))
    today = il_now.strftime('%Y-%m-%d')
    def _d(v, dflt):
        try:
            return datetime.strptime(v, '%Y-%m-%d').strftime('%Y-%m-%d')
        except (TypeError, ValueError):
            return dflt
    mine = request.args.get('mine') == '1'
    first_row = db.session.execute(_t("SELECT min(started_at) FROM call_logs")).scalar()
    first_il = first_row.replace(tzinfo=ZoneInfo('UTC')).astimezone(ZoneInfo('Asia/Jerusalem')) if first_row else None
    if request.args.get('range') == 'all' and first_il:
        start = first_il.strftime('%Y-%m-%d')
        end = today
    else:
        start = _d(request.args.get('start'), il_now.strftime('%Y-%m-01'))
        end = _d(request.args.get('end'), today)
    if end < start:
        start, end = end, start
    s_utc, e_utc = _il_day_range_to_utc(start, end)
    LOC = "timezone('Asia/Jerusalem', timezone('UTC', started_at))"
    excl = '' if mine else ' AND phone <> :adm'
    P = {'adm': ADMIN_PHONE, 's': s_utc, 'e': e_utc}
    def q(sql, **extra):
        return db.session.execute(_t(sql), {**P, **extra}).fetchall()
    AGG = ("count(*) AS calls, coalesce(sum(duration_seconds),0) AS secs, count(DISTINCT phone) AS phones, "
           "count(*) - count(duration_seconds) AS open, coalesce(max(duration_seconds),0) AS longest")
    def tot(where):
        r = q(f"SELECT {AGG} FROM call_logs WHERE 1=1 {where}{excl}")[0]
        d = dict(r._mapping)
        done = d['calls'] - d['open']
        d['avg'] = int(d['secs'] / done) if done else 0
        return d
    total_all = tot('')
    total_rng = tot(' AND started_at >= :s AND started_at < :e')
    new_callers = q(f"SELECT count(*) FROM (SELECT phone, min(started_at) f FROM call_logs WHERE 1=1{excl} GROUP BY phone) x "
                    "WHERE f >= :s AND f < :e")[0][0]
    months = q(f"SELECT to_char({LOC}, 'YYYY-MM') AS k, {AGG} FROM call_logs WHERE 1=1{excl} GROUP BY 1 ORDER BY 1 DESC")
    days = q(f"SELECT to_char({LOC}, 'YYYY-MM-DD') AS k, {AGG} FROM call_logs WHERE started_at >= :s AND started_at < :e{excl} "
             "GROUP BY 1 ORDER BY 1 DESC")
    hours = {int(r[0]): r for r in q(f"SELECT extract(hour FROM {LOC}) AS h, {AGG} FROM call_logs "
                                      f"WHERE started_at >= :s AND started_at < :e{excl} GROUP BY 1")}
    wdays = {int(r[0]): r for r in q(f"SELECT extract(dow FROM {LOC}) AS h, {AGG} FROM call_logs "
                                      f"WHERE started_at >= :s AND started_at < :e{excl} GROUP BY 1")}
    top = q(f"SELECT phone AS k, {AGG} FROM call_logs WHERE started_at >= :s AND started_at < :e{excl} "
            "GROUP BY phone ORDER BY secs DESC LIMIT 25")
    names = {c.phone: (c.id, c.name) for c in Customer.query.filter(Customer.phone.in_([r.k for r in top] or ['-'])).all()}
    return render_template('admin/calls_report.html', default_start=start, default_end=end, start=start, end=end,
                           today=today, mine=mine, admin_phone=ADMIN_PHONE, first_il=first_il,
                           total_all=total_all, total_rng=total_rng, new_callers=new_callers, months=months, days=days,
                           hours=hours, wdays=wdays, top=top, names=names,
                           day_dow={r.k: (datetime.strptime(r.k, '%Y-%m-%d').weekday() + 1) % 7 for r in days},
                           month_ends={r.k: ((datetime.strptime(r.k + '-01', '%Y-%m-%d') + timedelta(days=32)).replace(day=1)
                                             - timedelta(days=1)).strftime('%Y-%m-%d') for r in months},
                           month_start=il_now.strftime('%Y-%m-01'),
                           week_ago=(il_now - timedelta(days=6)).strftime('%Y-%m-%d'),
                           yesterday=(il_now - timedelta(days=1)).strftime('%Y-%m-%d'),
                           prev_m_start=(il_now.replace(day=1) - timedelta(days=1)).strftime('%Y-%m-01'),
                           prev_m_end=(il_now.replace(day=1) - timedelta(days=1)).strftime('%Y-%m-%d'))


@admin_bp.route('/calls-report/export')
@login_required
def calls_report_export():
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from models import CallLog
    from collections import defaultdict

    start_str = request.args.get('start', '')
    end_str = request.args.get('end', '')
    if not start_str or not end_str:
        flash('יש לבחור טווח תאריכים', 'error')
        return redirect(url_for('admin.calls_report'))

    start_utc, end_utc = _il_day_range_to_utc(start_str, end_str)

    calls = CallLog.query.filter(
        CallLog.started_at >= start_utc,
        CallLog.started_at < end_utc
    )
    if request.args.get('mine') != '1':
        from services.customer_auth import ADMIN_PHONE
        calls = calls.filter(CallLog.phone != ADMIN_PHONE)
    calls = calls.all()

    agg = defaultdict(lambda: {'count': 0, 'total_seconds': 0, 'incomplete': 0})
    for c in calls:
        a = agg[c.phone]
        a['count'] += 1
        if c.duration_seconds is not None:
            a['total_seconds'] += c.duration_seconds
        else:
            a['incomplete'] += 1  # שיחה שעדיין לא נרשם לה סיום (ננטשה/תקלה)

    def fmt_dur(seconds):
        seconds = int(seconds)
        h, rem = divmod(seconds, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'פילוח שיחות'
    ws.sheet_view.rightToLeft = True

    headers = ['מספר טלפון', 'מספר שיחות', 'זמן שיחה כולל', 'זמן שיחה כולל (שניות)', 'שיחות ללא סיום רשום']
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill(start_color='2563EB', end_color='2563EB', fill_type='solid')
        cell.alignment = Alignment(horizontal='center')

    rows = sorted(agg.items(), key=lambda kv: -kv[1]['total_seconds'])
    for phone, a in rows:
        ws.append([phone, a['count'], fmt_dur(a['total_seconds']), a['total_seconds'], a['incomplete']])

    total_calls = sum(a['count'] for a in agg.values())
    total_seconds = sum(a['total_seconds'] for a in agg.values())
    ws.append([])
    ws.append(['סה"כ', total_calls, fmt_dur(total_seconds), total_seconds, ''])
    for cell in ws[ws.max_row]:
        cell.font = Font(bold=True)

    # גיליונות סיכום לפי יום ולפי חודש (שעון ישראל)
    from zoneinfo import ZoneInfo
    _il, _utc = ZoneInfo('Asia/Jerusalem'), ZoneInfo('UTC')
    by_day = defaultdict(lambda: {'count': 0, 'secs': 0, 'phones': set()})
    by_month = defaultdict(lambda: {'count': 0, 'secs': 0, 'phones': set()})
    for c in calls:
        loc = c.started_at.replace(tzinfo=_utc).astimezone(_il)
        for key, bucket in ((loc.strftime('%Y-%m-%d'), by_day), (loc.strftime('%Y-%m'), by_month)):
            b = bucket[key]
            b['count'] += 1
            b['secs'] += c.duration_seconds or 0
            b['phones'].add(c.phone)
    for title, bucket in (('לפי יום', by_day), ('לפי חודש', by_month)):
        sh = wb.create_sheet(title)
        sh.sheet_view.rightToLeft = True
        sh.append(['תאריך' if bucket is by_day else 'חודש', 'שיחות', 'מספרים שונים', 'דקות שיחה', 'זמן שיחה (ש:ד:ש)', 'שניות'])
        for cell in sh[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill(start_color='2563EB', end_color='2563EB', fill_type='solid')
        for k in sorted(bucket):
            b = bucket[k]
            sh.append([k, b['count'], len(b['phones']), round(b['secs'] / 60, 2), fmt_dur(b['secs']), b['secs']])
        sh.append([])
        sh.append(['סה"כ', sum(b['count'] for b in bucket.values()), len({p for b in bucket.values() for p in b['phones']}),
                   round(total_seconds / 60, 2), fmt_dur(total_seconds), total_seconds])
        for cell in sh[sh.max_row]:
            cell.font = Font(bold=True)

    for sheet in wb.worksheets:
        for col in sheet.columns:
            max_length = max(len(str(cell.value or '')) for cell in col)
            sheet.column_dimensions[col[0].column_letter].width = max(max_length + 2, 12)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'calls_report_{start_str}_to_{end_str}.xlsx'
    )


# ==================== הודעה תפוצתית לכלל הלקוחות ====================
# הודעה חד-פעמית שנשלחת לכל הלקוחות עם כתובת מייל רשומה (לא קשור לשיחת
# CustomerMessage/thread ספציפית - זו הודעה כללית, לא שיחה עם לקוח יחיד).
# יש "שליחת ניסיון" לכתובת אחת לפני שמאשרים שליחה אמיתית לכולם - הטופס
# תמיד נטען מחדש עם אותו נושא/תוכן שהוזנו (render_template ולא redirect),
# כדי שכתיבת ניסיון לא תמחק את ההודעה שעדיין לא נשלחה לכולם.

def _broadcast_recipient_emails():
    """כתובות מייל ייחודיות של כל הלקוחות עם מייל רשום, בלי קשר לחסימה/יתרה -
    זו הודעה כללית, לא תמלול בתשלום. בלי מי שהסיר את עצמו מהתפוצה (בסנדגריד)."""
    from services import broadcast_unsub as BU
    rows = Customer.query.filter(Customer.email.isnot(None), Customer.email != '').all()
    seen = set(BU.suppressed_emails() or ())
    emails = []
    for c in rows:
        e = (c.email or '').strip()
        if e and e.lower() not in seen:
            seen.add(e.lower())
            emails.append(e)
    return emails


def _broadcast_email_html(subject, body, unsub_link='#'):
    """המייל המלא - אותה פונקציה משמשת לתצוגה המקדימה בעמוד, לשליחת הניסיון ולשליחה לכולם,
    כך שמה שרואים בצד הוא בדיוק מה שיישלח. התוכן מהעורך המעוצב (HTML מנוקה, ראה
    services/rich_email.py) או טקסט רגיל."""
    from markupsafe import escape
    from services import email_layout as L
    from services.rich_email import body_block
    from services.broadcast_unsub import footer_html
    card = L.title(str(escape(subject))) + body_block(body) + L.signature(can_reply=True)
    # קישור ההסרה: בשליחה - תגית שסנדגריד מחליף בקישור לדף ההסרה שלו (לא האתר שלנו)
    return L.wrap(card) + (footer_html(unsub_link) if unsub_link else '')


def _send_broadcast_email(to_email, subject, html):
    """Reply-To = כתובת הקליטה של המערכת: תשובה של לקוח נכנסת לממשק (להתכתבות של הלקוח
    לפי כתובת המייל שלו, או לתיבה הכללית) - לא הולכת לאיבוד."""
    import sendgrid
    from sendgrid.helpers.mail import Mail, Email, ReplyTo
    from sendgrid.helpers.mail import Asm, GroupId
    from routes.email_inbound import TRANSCRIBE_INBOUND_EMAIL
    from services import broadcast_unsub as BU
    sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
    gid = BU.group_id()
    html = BU.finalize(html, gid)
    message = Mail(
        from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
        to_emails=to_email,
        subject=subject,
        html_content=html,
    )
    message.reply_to = ReplyTo(TRANSCRIBE_INBOUND_EMAIL, 'תמלול פון')
    if gid:   # שיוך לקבוצת ההסרה - סנדגריד ממלא את הקישור, מוסיף כותרת List-Unsubscribe, ולא שולח למי שהוסר
        message.asm = Asm(GroupId(gid))
    sg.send(message)


def _send_broadcast_bg(subject, html, recipient_emails):
    """רץ ב-thread נפרד: שולח לכל הנמענים ברצף (לא thread לכל מייל - כדי לא
    להציף בהרבה threads כשיש הרבה לקוחות), עם לוג שגיאה לכל כתובת שנכשלה
    בלי לעצור את שאר השליחה."""
    sent, failed = 0, 0
    for email in recipient_emails:
        try:
            _send_broadcast_email(email, subject, html)
            sent += 1
        except Exception as e:
            failed += 1
            log.error(f"broadcast send failed (to={email}): {e}")
    log.info(f"הודעה תפוצתית הסתיימה: נשלחו {sent}, נכשלו {failed} (מתוך {len(recipient_emails)})")


def _broadcast_unsub_ctx():
    """לעמוד: האם יש קבוצת הסרה בסנדגריד, ומי הסיר את עצמו (עם השם, אם הוא לקוח)."""
    from services import broadcast_unsub as BU
    gid = BU.group_id()
    emails = BU.suppressed_emails() if gid else None
    rows = []
    for e in sorted(emails or ()):
        c = Customer.query.filter(func.lower(Customer.email) == e).first()
        rows.append({'email': e, 'name': (c.name or c.phone) if c else '', 'cid': c.id if c else None})
    return {'unsub_group': gid, 'unsub_list': rows, 'unsub_known': emails is not None}


@admin_bp.route('/broadcast/unsub/restore', methods=['POST'])
@login_required
def broadcast_unsub_restore():
    from services import broadcast_unsub as BU
    email = (request.form.get('email') or '').strip()
    flash(f'{email} הוחזר לרשימת התפוצה' if BU.restore(email) else 'ההחזרה לרשימה נכשלה')
    return redirect(url_for('admin.broadcast_message'))


@admin_bp.route('/broadcast', methods=['GET'])
@login_required
def broadcast_message():
    return render_template(
        'admin/broadcast.html', voice_broadcasts=_voice_messages_for(None),
        subject='', body='', test_email='',
        recipient_count=len(_broadcast_recipient_emails()),
        result=None, **_broadcast_unsub_ctx(),
    )


@admin_bp.route('/broadcast/preview', methods=['POST'])
@login_required
def broadcast_preview():
    """תצוגה מקדימה חיה בצד העורך - בדיוק ה-HTML שיישלח."""
    subject = (request.form.get('subject') or '').strip() or '(בלי נושא)'
    body = request.form.get('body') or ''
    resp = make_response(_broadcast_email_html(subject, body))
    resp.headers['Content-Type'] = 'text/html; charset=utf-8'
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@admin_bp.route('/broadcast/test', methods=['POST'])
@login_required
def broadcast_test():
    from services.rich_email import plain_text
    subject = (request.form.get('subject') or '').strip()
    body = (request.form.get('body') or '').strip()
    test_email = (request.form.get('test_email') or '').strip()
    recipient_count = len(_broadcast_recipient_emails())

    result = None
    if not subject or not plain_text(body):
        result = {'ok': False, 'text': 'יש למלא נושא ותוכן לפני שליחת ניסיון.'}
    elif not test_email:
        result = {'ok': False, 'text': 'יש להזין כתובת מייל לבדיקה.'}
    else:
        try:
            html = _broadcast_email_html(subject, body, unsub_link='#BCUNSUB#')
            _send_broadcast_email(test_email, f'[בדיקה] {subject}', html)
            result = {'ok': True, 'text': f'נשלח מייל בדיקה אל {test_email}. ההודעה נשארה כאן למטה - אפשר להמשיך לערוך או ללחוץ "שלח לכולם".'}
        except Exception as e:
            log.error(f"broadcast test send failed: {e}")
            result = {'ok': False, 'text': f'שגיאה בשליחת מייל הבדיקה: {e}'}

    return render_template(
        'admin/broadcast.html', voice_broadcasts=_voice_messages_for(None),
        subject=subject, body=body, test_email=test_email,
        recipient_count=recipient_count, result=result, **_broadcast_unsub_ctx(),
    )


@admin_bp.route('/broadcast/send', methods=['POST'])
@login_required
def broadcast_send():
    import threading
    from services.rich_email import plain_text
    subject = (request.form.get('subject') or '').strip()
    body = (request.form.get('body') or '').strip()
    recipient_emails = _broadcast_recipient_emails()

    result = None
    if not subject or not plain_text(body):
        result = {'ok': False, 'text': 'יש למלא נושא ותוכן.'}
    elif not recipient_emails:
        result = {'ok': False, 'text': 'אין כרגע אף לקוח עם מייל פעיל לשלוח אליו.'}
    else:
        html = _broadcast_email_html(subject, body, unsub_link='#BCUNSUB#')
        threading.Thread(
            target=_send_broadcast_bg,
            args=(subject, html, recipient_emails),
            daemon=True,
        ).start()
        result = {'ok': True, 'text': f'ההודעה נשלחת ברקע ל-{len(recipient_emails)} לקוחות. זה עשוי לקחת כמה דקות (ראה יומן השרת לפירוט תוצאה סופית).'}

    return render_template(
        'admin/broadcast.html', voice_broadcasts=_voice_messages_for(None),
        subject=subject, body=body, test_email='',
        recipient_count=len(recipient_emails), result=result, **_broadcast_unsub_ctx(),
    )


# ==================== תיבה כללית - מיילים ללא זיהוי לקוח ====================
# שרשורים עם גורמים שלא זוהו כלקוח רשום (לא נמצא מספר טלפון בנושא שתואם
# ללקוח קיים) - ראה routes/email_inbound.py: _find_customer_by_phone_anywhere.
# המנהל יכול להשיב במייל (בדיוק כמו שיחה עם לקוח - הצד השני יכול להשיב
# בחזרה וזה ימשיך את אותו שרשור), למחוק שרשור, או לשייך אותו ידנית ללקוח -
# שיוך מעתיק את כל ההודעות לתוך conversation_threads של אותו לקוח ומוחק
# את השרשור מהתיבה הכללית.

def _send_inbox_reply_email(to_email, subject, body, message_id, in_reply_to=None):
    """כמו _send_customer_conversation_email, אבל לשרשור אנונימי (לפי מייל,
    לא לקוח רשום) - נשלח ברקע (thread נפרד) כדי לא לעכב את התגובה למנהל."""
    from routes.email_inbound import TRANSCRIBE_INBOUND_EMAIL
    try:
        import sendgrid
        from sendgrid.helpers.mail import Mail, Email, ReplyTo, Header

        html = _service_message_html(body, phone=None)

        sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
        message = Mail(
            from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
            to_emails=to_email,
            subject=subject,
            html_content=html,
        )
        message.reply_to = ReplyTo(TRANSCRIBE_INBOUND_EMAIL, 'תמלול פון')
        message.header = Header('Message-ID', message_id)
        if in_reply_to:
            message.header = Header('In-Reply-To', in_reply_to)
            message.header = Header('References', in_reply_to)
        sg.send(message)
    except Exception as e:
        log.error(f"send_inbox_reply_email failed (to={to_email}): {e}")


@admin_bp.route('/inbox')
@login_required
def general_inbox():
    """התיבה הכללית היא עכשיו לשונית בתוך "הודעות למנהל"."""
    return redirect(url_for('admin.manager_messages', tab='inbox'))


def _handled_note_from_form():
    return (request.form.get('note') or '').strip()[:2000]


@admin_bp.route('/inbox/<int:id>/handled', methods=['POST'])
@login_required
def inbox_thread_handled(id):
    """סימון שרשור בתיבה הכללית כ"טופל", עם הסבר מה נעשה (חובה)."""
    from models import GeneralInboxMessage
    thread = GeneralInboxMessage.query.get_or_404(id)
    note = _handled_note_from_form()
    if not note:
        flash('⚠ יש לכתוב מה נעשה לפני הסימון "טופל"')
        return redirect(request.referrer or url_for('admin.manager_messages', tab='inbox'))
    thread.is_read = True
    thread.handled_note = note
    thread.handled_at = datetime.utcnow()
    db.session.commit()
    flash('✔ סומן כטופל')
    return redirect(url_for('admin.manager_messages', tab='inbox'))


@admin_bp.route('/threads/<int:tid>/handled', methods=['POST'])
@login_required
def customer_thread_handled(tid):
    """סימון שיחה עם לקוח כ"טופלה": כל ההודעות הנכנסות שלא טופלו מסומנות, וההסבר
    נשמר על ההודעה הנכנסת האחרונה."""
    thread = ConversationThread.query.get_or_404(tid)
    note = _handled_note_from_form()
    if not note:
        flash('⚠ יש לכתוב מה נעשה לפני הסימון "טופל"')
        return redirect(request.referrer or url_for('admin.manager_messages', tab='customers'))
    pending = (CustomerMessage.query.filter_by(thread_id=tid, direction='in', is_read=False)
               .order_by(CustomerMessage.created_at.asc()).all())
    now = datetime.utcnow()
    for m in pending:
        m.is_read = True
        m.handled_at = now
    if pending:
        pending[-1].handled_note = note
    db.session.commit()
    flash('✔ השיחה סומנה כטופלה')
    back = request.form.get('back')
    if back == 'customer':
        return redirect(url_for('admin.customer_detail', id=thread.customer_id) + f'#thread-{tid}')
    return redirect(url_for('admin.manager_messages', tab='customers'))


@admin_bp.route('/messages/<int:id>/handled', methods=['POST'])
@login_required
def manager_message_handled(id):
    """הודעת טלפון/מערכת - "טופל" עם הסבר: הסטטוס הופך ל'טופל' וההסבר נכתב בהערה."""
    msg = ManagerMessage.query.get_or_404(id)
    note = _handled_note_from_form()
    if not note:
        flash('⚠ יש לכתוב מה נעשה לפני הסימון "טופל"')
        return redirect(request.referrer or url_for('admin.manager_messages'))
    old = (msg.admin_note or '').strip()
    msg.admin_note = f'{old}\n✔ טופל: {note}' if old else f'✔ טופל: {note}'
    msg.status = 'done'
    db.session.commit()
    flash('✔ סומן כטופל')
    if _safe_back():
        return redirect(_safe_back())
    return redirect(url_for('admin.manager_messages', status=request.form.get('return_filter') or None))


@admin_bp.route('/inbox/<int:id>')
@login_required
def inbox_thread_detail(id):
    from models import GeneralInboxMessage
    thread = GeneralInboxMessage.query.get_or_404(id)
    # בכוונה לא מסמנים כנקרא בצפייה - רק בלחיצה על "טופל" (inbox_thread_handled)
    return render_template('admin/inbox_thread.html', thread=thread,
                           attachments=_attachments_for('inbox_message_id', [m.id for m in thread.messages]))


@admin_bp.route('/inbox/<int:id>/reply', methods=['POST'])
@login_required
def reply_inbox_thread(id):
    import threading, uuid as _uuid
    from models import GeneralInboxMessage, InboxMessage
    thread = GeneralInboxMessage.query.get_or_404(id)
    body = (request.form.get('body') or '').strip()
    if not body:
        flash('יש להזין תוכן להודעה')
        return redirect(url_for('admin.inbox_thread_detail', id=id))

    prev_out = InboxMessage.query.filter_by(thread_id=thread.id, direction='out') \
        .filter(InboxMessage.message_id.isnot(None)) \
        .order_by(InboxMessage.created_at.desc()).first()
    domain = (os.environ.get('SENDGRID_FROM_EMAIL', 'noreply@tamlulphone.co.il')).split('@')[-1]
    new_message_id = f"<inbox-{thread.id}-{_uuid.uuid4().hex}@{domain}>"

    msg = InboxMessage(thread_id=thread.id, direction='out', body=body, message_id=new_message_id)
    db.session.add(msg)
    db.session.commit()      # תשובה לא מסמנת "טופל" - רק הכפתור עם ההסבר

    reply_subject = thread.subject or 'תמלול פון'
    if not reply_subject.lower().startswith('re:'):
        reply_subject = f'Re: {reply_subject}'
    in_reply_to = prev_out.message_id if prev_out else None
    threading.Thread(
        target=_send_inbox_reply_email,
        args=(thread.from_email, reply_subject, body, new_message_id, in_reply_to),
        daemon=True,
    ).start()

    flash('ההודעה נשלחת...')
    return redirect(url_for('admin.inbox_thread_detail', id=id))


@admin_bp.route('/inbox/<int:id>/delete', methods=['POST'])
@login_required
def delete_inbox_message(id):
    from models import GeneralInboxMessage, InboxMessage
    thread = GeneralInboxMessage.query.get_or_404(id)
    from models import MessageAttachment
    ids = [m.id for m in InboxMessage.query.filter_by(thread_id=thread.id).all()]
    if ids:
        MessageAttachment.query.filter(MessageAttachment.inbox_message_id.in_(ids)).delete(synchronize_session=False)
    InboxMessage.query.filter_by(thread_id=thread.id).delete()
    db.session.delete(thread)
    db.session.commit()
    flash('השרשור נמחק')
    return redirect(url_for('admin.manager_messages', tab='inbox'))


@admin_bp.route('/inbox/<int:id>/assign', methods=['POST'])
@login_required
def assign_inbox_message(id):
    """משייך שרשור מהתיבה הכללית ללקוח לפי מספר טלפון - מעתיק את כל ההודעות
    (בשני הכיוונים, לפי הסדר) לתוך שיחה חדשה בחשבון שלו, ומוחק את השרשור
    מהתיבה הכללית."""
    from models import GeneralInboxMessage, InboxMessage, CustomerMessage, ConversationThread
    from routes.email_inbound import _normalize_israeli_phone
    thread = GeneralInboxMessage.query.get_or_404(id)
    phone = _normalize_israeli_phone(request.form.get('phone', ''))

    from services.customer_phones import find_customer_by_phone
    customer = find_customer_by_phone(phone) if phone else None
    if not customer:
        flash('לא נמצא לקוח עם מספר הטלפון הזה')
        return redirect(url_for('admin.inbox_thread_detail', id=id))

    new_thread = ConversationThread(customer_id=customer.id)
    db.session.add(new_thread)
    db.session.flush()

    inbox_messages = InboxMessage.query.filter_by(thread_id=thread.id) \
        .order_by(InboxMessage.created_at.asc()).all()
    for i, m in enumerate(inbox_messages):
        body = m.body
        if i == 0 and thread.subject:
            body = f'[נושא מקורי: {thread.subject}]\n{body}'
        new_msg = CustomerMessage(
            thread_id=new_thread.id, customer_id=customer.id,
            direction=m.direction, body=body, is_read=True,
        )
        db.session.add(new_msg)
        db.session.flush()
        from models import MessageAttachment
        MessageAttachment.query.filter_by(inbox_message_id=m.id).update(
            {'inbox_message_id': None, 'customer_message_id': new_msg.id}, synchronize_session=False)

    InboxMessage.query.filter_by(thread_id=thread.id).delete()
    db.session.delete(thread)
    db.session.commit()
    flash(f'השרשור שויך ללקוח {customer.phone}' + (f' ({customer.name})' if customer.name else ''))
    return redirect(url_for('admin.customer_detail', id=customer.id))


# ===================== העלאה ידנית להקראה + קבצים מצורפים להודעות =====================

def _attachments_for(field, ids):
    """{message_id: [MessageAttachment בלי התוכן עצמו]} - לתצוגה ליד כל הודעה."""
    from sqlalchemy.orm import defer
    from models import MessageAttachment
    if not ids:
        return {}
    col = getattr(MessageAttachment, field)
    out = {}
    for a in MessageAttachment.query.options(defer(MessageAttachment.file_data)).filter(col.in_(ids)) \
            .order_by(MessageAttachment.id).all():
        out.setdefault(getattr(a, field), []).append(a)
    return out


@admin_bp.route('/customers/<int:id>/manuscript-upload', methods=['POST'])
@login_required
def manuscript_upload(id):
    """המנהל מעלה קבצים להקראה עבור הלקוח (גם אם לא נשלחו כראוי). כמה קבצים / ZIP
    מאוחדים לקובץ PDF אחד לפי סדר השמות. החיוב - כרגיל, בעת שליחת המסמך המוכן."""
    from services.manuscript_merge import create_manuscript_page
    customer = Customer.query.get_or_404(id)
    files = [(f.filename, f.read()) for f in request.files.getlist('files') if f and f.filename]
    if not files:
        flash('לא נבחרו קבצים')
        return redirect(url_for('admin.customer_detail', id=id))
    try:
        page, note = create_manuscript_page(customer, files, (request.form.get('label') or '').strip() or None)
        flash(f'נוסף לתור ההקראה (דף #{page.id}): {note}')
    except ValueError as e:
        flash(f'לא נוסף להקראה: {e}')
    return redirect(url_for('admin.customer_detail', id=id))


@admin_bp.route('/attachments/<int:att_id>')
@login_required
def download_attachment(att_id):
    from io import BytesIO
    from flask import send_file
    from models import MessageAttachment
    a = MessageAttachment.query.get_or_404(att_id)
    return send_file(BytesIO(a.file_data or b''), download_name=a.filename or f'file_{a.id}',
                     mimetype=a.content_type or 'application/octet-stream', as_attachment=True)


@admin_bp.route('/attachments/to-manuscript', methods=['POST'])
@login_required
def attachments_to_manuscript():
    """מעביר את הקבצים של הודעה אחת להקראה: בשיחה עם לקוח - ללקוח הזה; בתיבה
    הכללית - ללקוח לפי הטלפון שהמנהל הקליד."""
    from models import MessageAttachment, CustomerMessage, InboxMessage
    from services.manuscript_merge import create_manuscript_page
    cmsg_id = request.form.get('customer_message_id', type=int)
    imsg_id = request.form.get('inbox_message_id', type=int)
    if cmsg_id:
        msg = CustomerMessage.query.get_or_404(cmsg_id)
        customer = Customer.query.get(msg.customer_id)
        atts = MessageAttachment.query.filter_by(customer_message_id=cmsg_id).order_by(MessageAttachment.id).all()
        back = url_for('admin.customer_detail', id=customer.id) + f'#thread-{msg.thread_id}'
    elif imsg_id:
        msg = InboxMessage.query.get_or_404(imsg_id)
        back = url_for('admin.inbox_thread_detail', id=msg.thread_id)
        from routes.email_inbound import _normalize_israeli_phone
        from services.customer_phones import find_customer_by_phone
        phone = _normalize_israeli_phone(request.form.get('phone', ''))
        customer = find_customer_by_phone(phone) if phone else None
        if not customer:
            flash('לא נמצא לקוח עם מספר הטלפון הזה')
            return redirect(back)
        atts = MessageAttachment.query.filter_by(inbox_message_id=imsg_id).order_by(MessageAttachment.id).all()
    else:
        flash('בקשה לא תקינה')
        return redirect(url_for('admin.dashboard'))
    if not atts:
        flash('אין בהודעה הזו קבצים')
        return redirect(back)
    try:
        page, note = create_manuscript_page(customer, [(a.filename, a.file_data) for a in atts])
        for a in atts:
            a.manuscript_page_id = page.id
        db.session.commit()
        flash(f'הקבצים הועברו להקראה של {customer.name or customer.phone} (דף #{page.id}): {note}')
    except ValueError as e:
        flash(f'לא הועבר להקראה: {e}')
    return redirect(back)


# ===================== מוסדות (ניהול מוסד - super-admin) =====================

@admin_bp.route('/institutions')
@login_required
def institutions():
    from models import Institution
    insts = Institution.query.order_by(Institution.created_at.desc()).all()
    return render_template('admin/institutions.html', institutions=insts)


@admin_bp.route('/institutions/create', methods=['POST'])
@login_required
def create_institution():
    import random, string
    from models import Institution
    name = (request.form.get('name') or '').strip()
    email = (request.form.get('email') or '').strip() or None
    phone = (request.form.get('phone') or '').strip() or None
    if not name or not (email or phone):
        flash('יש להזין שם, ולפחות מייל או טלפון')
        return redirect(url_for('admin.institutions'))

    inst = Institution(
        name=name, email=email, phone=phone,
    )
    from services.security import issue_login_code
    code = issue_login_code(inst)     # נשמר רק כגיבוב - הקוד מוצג כאן פעם אחת בלבד
    db.session.add(inst)
    db.session.commit()
    flash(f'המוסד "{name}" נוצר - קוד כניסה ראשוני: {code} (מוצג פעם אחת בלבד - שמרו אותו)')
    return redirect(url_for('admin.institutions'))


@admin_bp.route('/institutions/<int:inst_id>')
@login_required
def institution_detail(inst_id):
    from models import Institution, Customer, InstitutionChargeLog
    inst = Institution.query.get_or_404(inst_id)
    students = Customer.query.filter_by(institution_id=inst.id).all()
    charges = InstitutionChargeLog.query.filter_by(institution_id=inst.id).order_by(InstitutionChargeLog.created_at.desc()).limit(20).all()
    from models import InstitutionLoginLog
    logins = InstitutionLoginLog.query.filter_by(institution_id=inst.id).order_by(
        InstitutionLoginLog.created_at.desc()).limit(15).all()
    return render_template('admin/institution_detail.html', inst=inst, students=students, charges=charges, logins=logins,
                           now_utc=__import__('datetime').datetime.utcnow())


@admin_bp.route('/institutions/<int:inst_id>/billing-unit', methods=['POST'])
@login_required
def institution_billing_unit(inst_id):
    """מחירון למוסד: לפי 20 דקות (ברירת מחדל) או 5 דקות - חל על ההעלאות של המוסד ועל תלמידים
    שאין להם מחירון אישי בכרטיס."""
    from models import Institution
    inst = Institution.query.get_or_404(inst_id)
    inst.billing_unit = 5 if request.form.get('billing_unit') == '5' else None
    db.session.commit()
    flash('המחירון של המוסד עודכן: ' + ('חיוב לפי 5 דקות' if inst.billing_unit == 5 else 'חיוב לפי 20 דקות (רגיל)'))
    return redirect(url_for('admin.institution_detail', inst_id=inst_id))


@admin_bp.route('/institutions/<int:inst_id>/adjust-balance', methods=['POST'])
@login_required
def adjust_institution_balance(inst_id):
    from models import Institution
    inst = Institution.query.get_or_404(inst_id)
    try:
        amount = float(request.form.get('amount'))
    except (TypeError, ValueError):
        flash('סכום לא תקין')
        return redirect(url_for('admin.institution_detail', inst_id=inst.id))
    inst.balance = (inst.balance or 0) + amount
    # נרשם ביומן החיובים של המוסד (מופיע בהיסטוריה ובדוח העלויות)
    from models import InstitutionChargeLog
    db.session.add(InstitutionChargeLog(institution_id=inst.id, amount=amount, status='manual',
                                        provider_ref='עדכון ידני ע"י המנהל'))
    db.session.commit()
    if amount > 0:
        try:
            from routes.dictate import trigger_pending_manuscripts
            trigger_pending_manuscripts(institution_id=inst.id)
        except Exception:
            pass
        try:
            from routes.institution_transcribe import release_pending_async
            release_pending_async(inst.id)
        except Exception:
            pass
    flash('היתרה עודכנה')
    return redirect(url_for('admin.institution_detail', inst_id=inst.id))


@admin_bp.route('/institutions/<int:inst_id>/toggle-block', methods=['POST'])
@login_required
def toggle_institution_block(inst_id):
    from models import Institution
    inst = Institution.query.get_or_404(inst_id)
    inst.is_blocked = not inst.is_blocked
    db.session.commit()
    flash('המוסד נחסם' if inst.is_blocked else 'החסימה בוטלה')
    return redirect(url_for('admin.institution_detail', inst_id=inst.id))


@admin_bp.route('/institutions/<int:inst_id>/delete', methods=['POST'])
@login_required
def delete_institution(inst_id):
    """מחיקת מוסד. התלמידים לא נמחקים - הם מנותקים מהמוסד והופכים ללקוחות רגילים
    (בדיוק כמו "הורדת תלמיד" בממשק המוסד), עם היתרה וההיסטוריה שלהם. נמחקים:
    המוסד, יומן החיובים שלו, התמלולים שהעלה בעצמו ובקשות קישור תלמידים.
    יתרת המוסד עצמו (Institution.balance) אובדת - לכן נדרש להקליד את שם המוסד."""
    from models import Institution, InstitutionChargeLog, InstitutionUpload, StudentLinkRequest
    inst = Institution.query.get_or_404(inst_id)
    if (request.form.get('confirm_name') or '').strip() != (inst.name or '').strip():
        flash('המוסד לא נמחק - שם המוסד שהוקלד לא תואם')
        return redirect(url_for('admin.institution_detail', inst_id=inst.id))
    name, balance = inst.name, float(inst.balance or 0)
    students = Customer.query.filter_by(institution_id=inst.id).all()
    for st in students:
        st.institution_id = None
        st.student_number = None
        st.self_funded = 0.0
        st.is_institution_self = False
    InstitutionChargeLog.query.filter_by(institution_id=inst.id).delete()
    from models import InstitutionLoginLog
    InstitutionLoginLog.query.filter_by(institution_id=inst.id).delete()
    from models import InstitutionChatMessage
    InstitutionChatMessage.query.filter_by(institution_id=inst.id).delete()
    InstitutionUpload.query.filter_by(institution_id=inst.id).delete()
    StudentLinkRequest.query.filter_by(institution_id=inst.id).delete()
    db.session.delete(inst)
    db.session.commit()
    logging.getLogger(__name__).warning(
        f'institution {inst_id} "{name}" deleted by {getattr(current_user, "username", "?")}: '
        f'{len(students)} students unlinked, institution balance {balance:.2f} discarded')
    flash(f'המוסד "{name}" נמחק. {len(students)} תלמידים הפכו ללקוחות רגילים (עם היתרה שלהם)'
          + (f'. יתרת המוסד (₪{balance:.2f}) נמחקה' if balance else ''))
    return redirect(url_for('admin.institutions'))


@admin_bp.route('/institutions/<int:inst_id>/cost-report')
@login_required
def institution_cost_report(inst_id):
    from models import Institution
    from services import institution_cost_report as R
    inst = Institution.query.get_or_404(inst_id)
    data = R.build_xlsx(inst, request.args.get('from') or None, request.args.get('to') or None)
    from flask import send_file
    import io as _io
    return send_file(_io.BytesIO(data), as_attachment=True, download_name=R.filename(inst),
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@admin_bp.route('/institutions/<int:inst_id>/unlock', methods=['POST'])
@login_required
def institution_unlock(inst_id):
    from models import Institution
    from services.security import inst_clear_fails
    inst = Institution.query.get_or_404(inst_id)
    inst_clear_fails(inst)
    db.session.commit()
    flash('נעילת הכניסה של המוסד שוחררה')
    return redirect(url_for('admin.institution_detail', inst_id=inst.id))


@admin_bp.route('/institutions/<int:inst_id>/regenerate-code', methods=['POST'])
@login_required
def regenerate_institution_code(inst_id):
    import random, string
    from models import Institution
    inst = Institution.query.get_or_404(inst_id)
    from services import security as sec
    code = sec.issue_login_code(inst)
    inst.password_hash = None  # חוזר למצב "כניסה ראשונה" עם הקוד החדש (וכל המחוברים מתנתקים)
    sec.inst_clear_fails(inst)
    db.session.commit()
    flash(f'קוד כניסה חדש למוסד: {code} (מוצג פעם אחת בלבד)')
    return redirect(url_for('admin.institution_detail', inst_id=inst.id))


# ==================== בקשות פיתוח + הסברים מוכנים על פיתוחים קיימים ====================
# עמוד אחד עם שתי לשוניות: (1) בקשות שלקוחות ביקשו / רעיונות לפיתוח עתידי, עם סטטוס;
# (2) הסברים קצרים מוכנים על השירותים הקיימים - להעתקה ושליחה ללקוחות (גם להודעה התפוצתית).

DEV_STATUSES = [('new', 'חדש'), ('planned', 'מתוכנן'), ('in_progress', 'בעבודה'), ('done', 'בוצע'), ('rejected', 'לא יבוצע')]
DEV_PRIORITIES = [('high', 'דחוף'), ('normal', 'רגיל'), ('low', 'נמוך')]

_DEFAULT_FEATURES = [
    ('⚡ מערכת מהירה', 'המעבר בין השלוחות בטלפון מהיר, בלי המתנות מיותרות.'),
    ('🎯 תמלול מדויק', 'מנוע התמלול כותב שמות של רבנים, ספרים, מוסדות ומקומות בדיוק כפי שנאמרו.'),
    ('📂 שלוחה 8 - המסמכים שלכם', 'בשלוחה 8 שומעים את רשימת המסמכים הקודמים (עד 200 אחרונים): תמלולים, כתבי יד וקלדנות דיגיטלית. '
     'כל מסמך אפשר לקבל שוב - במייל ללא עלות, או בפקס.'),
    ('🎙️ שליטה בהקלטה', 'בסיום ההקלטה אפשר לבחור: לשלוח לתמלול, להקליט מחדש, או להמשיך להקליט מהמקום שבו עצרתם.'),
    ('🆓 הקלטה שנקטעה - בלי חיוב', 'הקלטה קצרה מ-6 שניות (למשל לחיצה בטעות) לא נשלחת לתמלול ולא מחויבת.'),
    ('📧 שליחת קבצים במייל', 'אפשר לשלוח הקלטות גדולות במיוחד, קישור מ-Google Drive או מג\'מבו מייל במקום קובץ מצורף, '
     'ולקלדנות דיגיטלית - כמה תמונות/PDF יחד או תיקייה דחוסה (ZIP), שיאוחדו למסמך אחד לפי סדר שמות הקבצים.'),
    ('✉️ מיילים ברורים', 'עיצוב קריא לכל המיילים, קישור ישיר לטעינת הארנק בכל מייל, הסבר מיידי אם נשלח מייל בלי מספר טלפון בנושא, '
     'ואפשר להשיב ישירות למיילים שלנו - התשובה מגיעה אלינו.'),
    ('💳 עדכון מייל בטעינת ארנק', 'בטעינת ארנק בנדרים פלוס, כתבו בשדה ההערות "עדכון מייל" - והכתובת שהזנתם בתשלום תעודכן אצלנו אוטומטית.'),
    ('📑 דוח עלויות', 'אפשר לבקש דוח עלויות: קובץ מסודר עם סיכום לפי סוג שירות ופירוט של כל התנועות לתקופה שתבחרו.'),
]


def _dev_seed_features():
    """פעם אחת בלבד (גם אם אחר כך מוחקים הכל) - ממלא את ההסברים ההתחלתיים."""
    from models import FeatureNote
    if get_setting('feature_notes_seeded', '') == '1':
        return
    if FeatureNote.query.count() == 0:
        for i, (t, b) in enumerate(_DEFAULT_FEATURES):
            db.session.add(FeatureNote(title=t, body=b, position=i))
        db.session.commit()
    set_setting('feature_notes_seeded', '1')


@admin_bp.route('/dev-requests')
@login_required
def dev_requests():
    from models import DevRequest, FeatureNote
    _dev_seed_features()
    tab = request.args.get('tab', 'requests')
    status = request.args.get('status', 'open')
    q = DevRequest.query
    if status == 'open':
        q = q.filter(DevRequest.status.in_(('new', 'planned', 'in_progress')))
    elif status in dict(DEV_STATUSES):
        q = q.filter(DevRequest.status == status)
    from sqlalchemy import case
    prio_order = case({'high': 0, 'normal': 1, 'low': 2}, value=DevRequest.priority, else_=1)
    reqs = q.order_by(prio_order, DevRequest.created_at.desc()).all()
    counts = dict(db.session.query(DevRequest.status, func.count(DevRequest.id)).group_by(DevRequest.status).all())
    counts['open'] = sum(counts.get(k, 0) for k in ('new', 'planned', 'in_progress'))
    features = FeatureNote.query.order_by(FeatureNote.position, FeatureNote.id).all()
    return render_template('admin/dev_requests.html', tab=tab, status=status, reqs=reqs, counts=counts,
                           features=features, statuses=DEV_STATUSES, priorities=DEV_PRIORITIES)


@admin_bp.route('/dev-requests/save', methods=['POST'])
@login_required
def dev_request_save():
    from models import DevRequest
    rid = request.form.get('id', type=int)
    r = DevRequest.query.get_or_404(rid) if rid else DevRequest()
    title = (request.form.get('title') or '').strip()
    if not title:
        flash('יש לכתוב כותרת לבקשה')
        return redirect(url_for('admin.dev_requests'))
    r.title = title[:300]
    r.details = (request.form.get('details') or '').strip()
    r.requested_by = (request.form.get('requested_by') or '').strip()[:200]
    r.priority = request.form.get('priority') if request.form.get('priority') in dict(DEV_PRIORITIES) else 'normal'
    new_status = request.form.get('status') or r.status or 'new'
    if new_status in dict(DEV_STATUSES):
        if new_status == 'done' and r.status != 'done':
            r.done_at = datetime.utcnow()
        r.status = new_status
    r.updated_at = datetime.utcnow()
    if not rid:
        db.session.add(r)
    db.session.commit()
    flash('הבקשה נשמרה' if rid else 'הבקשה נוספה')
    return redirect(url_for('admin.dev_requests', status=request.form.get('back_status', 'open')))


@admin_bp.route('/dev-requests/<int:rid>/status', methods=['POST'])
@login_required
def dev_request_status(rid):
    from models import DevRequest
    r = DevRequest.query.get_or_404(rid)
    st = request.form.get('status')
    if st in dict(DEV_STATUSES):
        if st == 'done' and r.status != 'done':
            r.done_at = datetime.utcnow()
        r.status = st
        r.updated_at = datetime.utcnow()
        db.session.commit()
    return redirect(url_for('admin.dev_requests', status=request.form.get('back_status', 'open')))


@admin_bp.route('/dev-requests/<int:rid>/delete', methods=['POST'])
@login_required
def dev_request_delete(rid):
    from models import DevRequest
    db.session.delete(DevRequest.query.get_or_404(rid))
    db.session.commit()
    flash('הבקשה נמחקה')
    return redirect(url_for('admin.dev_requests', status=request.form.get('back_status', 'open')))


@admin_bp.route('/dev-requests/<int:rid>/to-feature', methods=['POST'])
@login_required
def dev_request_to_feature(rid):
    """בקשה שבוצעה -> הסבר מוכן ללקוחות (טיוטה מהכותרת והפירוט, לעריכה בלשונית ההסברים)."""
    from models import DevRequest, FeatureNote
    r = DevRequest.query.get_or_404(rid)
    pos = (db.session.query(func.max(FeatureNote.position)).scalar() or 0) + 1
    db.session.add(FeatureNote(title=r.title, body=r.details or '', position=pos))
    if r.status != 'done':
        r.status, r.done_at = 'done', datetime.utcnow()
    db.session.commit()
    flash('נוסף הסבר חדש בלשונית "פיתוחים קיימים" - כדאי לעבור על הניסוח לפני ששולחים ללקוחות')
    return redirect(url_for('admin.dev_requests', tab='features'))


@admin_bp.route('/dev-features/save', methods=['POST'])
@login_required
def dev_feature_save():
    from models import FeatureNote
    fid = request.form.get('id', type=int)
    title = (request.form.get('title') or '').strip()
    if not title:
        flash('יש לכתוב כותרת')
        return redirect(url_for('admin.dev_requests', tab='features'))
    f = FeatureNote.query.get_or_404(fid) if fid else FeatureNote(
        position=(db.session.query(func.max(FeatureNote.position)).scalar() or 0) + 1)
    f.title = title[:200]
    f.body = (request.form.get('body') or '').strip()
    f.updated_at = datetime.utcnow()
    if not fid:
        db.session.add(f)
    db.session.commit()
    flash('ההסבר נשמר')
    return redirect(url_for('admin.dev_requests', tab='features'))


@admin_bp.route('/dev-features/<int:fid>/move', methods=['POST'])
@login_required
def dev_feature_move(fid):
    from models import FeatureNote
    items = FeatureNote.query.order_by(FeatureNote.position, FeatureNote.id).all()
    idx = next((i for i, x in enumerate(items) if x.id == fid), None)
    j = idx + (-1 if request.form.get('dir') == 'up' else 1) if idx is not None else None
    if idx is not None and 0 <= j < len(items):
        items[idx], items[j] = items[j], items[idx]
        for i, x in enumerate(items):
            x.position = i
        db.session.commit()
    return redirect(url_for('admin.dev_requests', tab='features'))


@admin_bp.route('/dev-features/<int:fid>/delete', methods=['POST'])
@login_required
def dev_feature_delete(fid):
    from models import FeatureNote
    db.session.delete(FeatureNote.query.get_or_404(fid))
    db.session.commit()
    flash('ההסבר נמחק')
    return redirect(url_for('admin.dev_requests', tab='features'))


# ---------------------------------------------------------------------------
# משימות למנהל - לוח שנה, תזכורות, וחלון שקופץ בכל עמוד (services/admin_tasks.py)
# ---------------------------------------------------------------------------
@admin_bp.route('/tasks')
@login_required
def admin_tasks():
    from services import admin_tasks as AT
    from models import AdminTask
    now_local = datetime.now(AT._tz())
    try:
        y = int(request.args.get('y') or now_local.year)
        m = int(request.args.get('m') or now_local.month)
        if not 1 <= m <= 12:
            raise ValueError
    except ValueError:
        y, m = now_local.year, now_local.month
    try:
        picked = datetime.strptime(request.args.get('d') or '', '%Y-%m-%d').date()
    except ValueError:
        picked = None
    prev_y, prev_m = (y - 1, 12) if m == 1 else (y, m - 1)
    next_y, next_m = (y + 1, 1) if m == 12 else (y, m + 1)
    day_start = datetime(now_local.year, now_local.month, now_local.day)
    today = (AdminTask.query.filter(AdminTask.kind == 'scheduled', AdminTask.status == 'open',
                                    AdminTask.due_at < AT.to_utc(day_start + timedelta(days=1)))
             .order_by(AdminTask.due_at).all())
    upcoming = (AdminTask.query.filter(AdminTask.kind == 'scheduled', AdminTask.status == 'open',
                                       AdminTask.due_at >= AT.to_utc(day_start + timedelta(days=1)))
                .order_by(AdminTask.due_at).limit(30).all())
    reminders = (AdminTask.query.filter_by(kind='reminder', status='open')
                 .order_by(AdminTask.next_remind_at).all())
    done = (AdminTask.query.filter(AdminTask.status == 'done')
            .order_by(AdminTask.done_at.desc()).limit(30).all())
    from services.tasks import MONTHS_HE
    try:
        wk = max(0, min(52, int(request.args.get('w') or 0)))      # 0 = השבוע, 1 = שבוע שעבר...
    except ValueError:
        wk = 0
    report = AT.weekly_report(AT.week_start(now_local.date()) - timedelta(days=7 * wk))
    cust_ids = {t.customer_id for t in today + upcoming + reminders + done if t.customer_id}
    for wkrow in AT.month_grid(y, m):
        for dd in wkrow:
            cust_ids |= {t.customer_id for t in dd['tasks'] if t.customer_id}
    cust_names = {c.id: (c.name or c.phone) for c in Customer.query.filter(Customer.id.in_(cust_ids)).all()} if cust_ids else {}
    settings = {k: AT.get_setting(k) for k in AT.SETTING_DEFAULTS}
    return render_template('admin/tasks.html', weeks=AT.month_grid(y, m), y=y, m=m, month_name=MONTHS_HE[m],
                           categories=AT.CATEGORIES, cat_color=AT.CAT_COLOR, cat_name=AT.CAT_NAME, picked=picked,
                           report=report, wk=wk, cust_names=cust_names, settings=settings,
                           report_email=AT.report_email(),
                           prev_y=prev_y, prev_m=prev_m, next_y=next_y, next_m=next_m,
                           today_date=now_local.date(), today=today, upcoming=upcoming, reminders=reminders,
                           done=done, intervals=AT.INTERVALS, to_local=AT.to_local,
                           task_links={t.id: L for t in list(today) + list(upcoming) for L in [AT.links_payload(t.id)] if L},
                           interval_label=AT.interval_label, now_utc=datetime.utcnow(),
                           default_dt=(now_local + timedelta(hours=1)).strftime('%Y-%m-%dT%H:00'))


def _tasks_back():
    """אחרי פעולה - חזרה לאותו עמוד בדיוק (אותו חודש / כרטיס לקוח), לא לחודש הנוכחי."""
    from urllib.parse import urlparse
    ref = request.referrer or ''
    u = urlparse(ref)
    if u.path.startswith('/admin/') and (not u.netloc or u.netloc == request.host):
        return u.path + ('?' + u.query if u.query else '')
    return url_for('admin.admin_tasks')


@admin_bp.route('/tasks/create', methods=['POST'])
@login_required
def admin_task_create():
    from services import admin_tasks as AT
    kind = request.form.get('kind', 'scheduled')
    due_local = None
    if kind == 'scheduled':
        try:
            due_local = datetime.strptime(request.form.get('due', ''), '%Y-%m-%dT%H:%M')
        except ValueError:
            due_local = None
    cust_id = None
    ph = (request.form.get('customer_phone') or '').strip()
    if ph:
        from services.customer_phones import find_customer_by_phone
        c = find_customer_by_phone(ph)
        cust_id = c.id if c else None
    if not cust_id and str(request.form.get('customer_id') or '').isdigit():      # מכרטיס לקוח
        c = Customer.query.get(int(request.form.get('customer_id')))
        cust_id = c.id if c else None
    t, err = AT.create(request.form.get('title'), request.form.get('details'), kind=kind, due_local=due_local,
                       interval_minutes=request.form.get('interval'), customer_id=cust_id,
                       category=request.form.get('category'))
    flash('המשימה נשמרה' if t else f'לא נשמר: {err}')
    if request.form.get('back') == 'customer' and cust_id:
        return redirect(url_for('admin.customer_detail', id=cust_id) + '#sec-mytasks')
    return redirect(_tasks_back())


@admin_bp.route('/tasks/open.json')
@login_required
def admin_tasks_open_json():
    """המשימות הפתוחות - לבחירה בחלון "📌 למשימה" שליד כל הודעה."""
    from services import admin_tasks as AT
    from models import AdminTask, AdminTaskLink
    rows = (AdminTask.query.filter(AdminTask.status == 'open')
            .order_by(AdminTask.due_at.is_(None), AdminTask.due_at).limit(200).all())
    counts = dict(db.session.query(AdminTaskLink.task_id, func.count()).group_by(AdminTaskLink.task_id).all())
    out = []
    for t in rows:
        loc = AT.to_local(t.due_at)
        out.append({'id': t.id, 'title': t.title, 'when': loc.strftime('%d/%m/%Y %H:%M') if loc else AT.interval_label(t.interval_minutes),
                    'links': counts.get(t.id, 0), 'details': (t.details or '')[:120]})
    return jsonify({'tasks': out})


@admin_bp.route('/tasks/link', methods=['POST'])
@login_required
def admin_task_link():
    """צירוף הודעה למשימה: חדשה (כותרת + תאריך) או קיימת. כשהמועד מגיע - המשימה קופצת עם כל ההודעות שצורפו."""
    from services import admin_tasks as AT
    from models import AdminTask
    f = request.form
    try:
        if f.get('mode') == 'existing':
            t = AdminTask.query.get(int(f.get('task_id') or 0))
            if not t or t.status != 'open':
                return jsonify({'ok': False, 'error': 'המשימה לא נמצאה או שכבר נסגרה'}), 400
        else:
            try:
                due_local = datetime.strptime(f.get('due', ''), '%Y-%m-%dT%H:%M')
            except ValueError:
                return jsonify({'ok': False, 'error': 'חובה לבחור תאריך ושעה'}), 400
            cid = int(f['customer_id']) if str(f.get('customer_id') or '').isdigit() else None
            # הפירוט רשות - ההודעות עצמן מוצגות במשימה (source='message' פוטר מחובת הפירוט)
            t, err = AT.create(f.get('title'), f.get('details') or '', kind='scheduled', source='message',
                               due_local=due_local, category=f.get('category') or ('customers' if cid else None))
            if not t:
                return jsonify({'ok': False, 'error': err}), 400
        cid = int(f['customer_id']) if str(f.get('customer_id') or '').isdigit() else None
        AT.link_item(t, f.get('kind'), int(f.get('ref_id') or 0), customer_id=cid, phone=f.get('phone'),
                     label=f.get('label'), url=f.get('url'))
        AT.mark_handled(f.get('kind'), int(f.get('ref_id') or 0), t)    # עבר למשימה = טופל (הסימון האדום יורד)
        loc = AT.to_local(t.due_at)
        return jsonify({'ok': True, 'task': {'id': t.id, 'title': t.title, 'when': loc.strftime('%d/%m') if loc else ''}})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 400


@admin_bp.route('/tasks/links/<int:lid>/delete', methods=['POST'])
@login_required
def admin_task_link_delete(lid):
    from models import AdminTaskLink
    l = AdminTaskLink.query.get_or_404(lid)
    db.session.delete(l)
    db.session.commit()
    if request.accept_mimetypes.best == 'application/json' or request.is_json:
        return jsonify({'ok': True})
    flash('ההודעה הוסרה מהמשימה')
    return redirect(_tasks_back())


@admin_bp.route('/tasks/<int:tid>/move', methods=['POST'])
@login_required
def admin_task_move(tid):
    """גרירת משימה ליום אחר בלוח."""
    from services import admin_tasks as AT
    err = AT.move(tid, (request.get_json(silent=True) or {}).get('date'))
    return jsonify({'ok': not err, 'error': err})


@admin_bp.route('/tasks/settings', methods=['POST'])
@login_required
def admin_tasks_settings():
    from services import admin_tasks as AT
    for k in ('admin_tasks_tzintuk', 'admin_tasks_tzintuk_reminders', 'admin_tasks_weekly_email'):
        AT.set_setting(k, '1' if request.form.get(k) else '0')
    email = (request.form.get('admin_tasks_report_email') or '').strip()
    if email and '@' not in email:
        flash('כתובת המייל לא תקינה')
    else:
        AT.set_setting('admin_tasks_report_email', email)
        flash('ההגדרות נשמרו')
    return redirect(_tasks_back())


@admin_bp.route('/tasks/report/send', methods=['POST'])
@login_required
def admin_tasks_report_send():
    """שליחת הדוח השבועי במייל עכשיו (לבדיקה)."""
    from services import admin_tasks as AT
    from services.customer_mail import _send
    to = AT.report_email()
    if not to:
        flash('לא הוגדרה כתובת מייל לדוח')
        return redirect(url_for('admin.admin_tasks'))
    try:
        wk = max(0, int(request.form.get('w') or 0))
    except ValueError:
        wk = 0
    start = AT.week_start(datetime.now(AT._tz()).date()) - timedelta(days=7 * wk)
    try:
        _send(to, f'דוח משימות שבועי {start.strftime("%d/%m")}', AT.weekly_html(start), from_name='מערכת התמלול')
        flash(f'הדוח נשלח ל-{to}')
    except Exception as e:
        flash(f'השליחה נכשלה: {str(e)[:150]}')
    return redirect(url_for('admin.admin_tasks', w=wk))


@admin_bp.route('/tasks/due')
@login_required
def admin_tasks_due():
    """נבדק מכל עמוד בממשק כל 30 שניות - המשימות שהחלון שלהן צריך להיות פתוח עכשיו."""
    from services import admin_tasks as AT
    from models import AdminTask
    try:
        due = AT.due_now()
        now_local = datetime.now(AT._tz())
        end = AT.to_utc(datetime(now_local.year, now_local.month, now_local.day) + timedelta(days=1))
        today_open = AdminTask.query.filter(AdminTask.kind == 'scheduled', AdminTask.status == 'open',
                                            AdminTask.due_at < end).count()
        return jsonify({'ok': True, 'due': [AT.payload(t) for t in due], 'today_open': today_open})
    except Exception as e:
        db.session.rollback()
        return jsonify({'ok': False, 'error': str(e)[:200]})


@admin_bp.route('/tasks/<int:tid>/done', methods=['POST'])
@login_required
def admin_task_done(tid):
    from services import admin_tasks as AT
    err = AT.mark_done(tid, request.form.get('note') or (request.get_json(silent=True) or {}).get('note', ''))
    if request.accept_mimetypes.best == 'application/json' or request.is_json:
        return jsonify({'ok': not err, 'error': err})
    flash(err or 'סומן כבוצע')
    return redirect(_tasks_back())


@admin_bp.route('/tasks/<int:tid>/snooze', methods=['POST'])
@login_required
def admin_task_snooze(tid):
    from services import admin_tasks as AT
    err = AT.snooze(tid)
    return jsonify({'ok': not err, 'error': err})


@admin_bp.route('/tasks/<int:tid>/cancel', methods=['POST'])
@login_required
def admin_task_cancel(tid):
    from services import admin_tasks as AT
    flash('המשימה נמחקה' if AT.cancel(tid) else 'המשימה לא נמצאה')
    return redirect(_tasks_back())


# ───────────────────────── ניתוח פרסומות ─────────────────────────

def _ad_info(customer):
    """מקור הלקוח (פרסום) לכרטיס הלקוח: שם, משוער/ידני, ורשימת הפרסומים לבחירה."""
    if customer.institution_id:
        return None
    try:
        from models import AdCampaign
        from services import ads_analytics as AA
        camps = AdCampaign.query.order_by(AdCampaign.start_date.desc()).all()
        key, name, manual = AA.customer_source(customer, {c.id: c for c in camps}, camps)
        return {'key': key, 'name': name, 'manual': manual, 'campaigns': camps}
    except Exception as e:
        db.session.rollback()
        logging.getLogger(__name__).warning(f'ad info: {e}')
        return None


def _parse_day(v):
    try:
        return datetime.strptime((v or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


@admin_bp.route('/ads')
@login_required
def ads():
    from services import ads_analytics as AA
    data = AA.build(_parse_day(request.args.get('from')), _parse_day(request.args.get('to')),
                    (request.args.get('kind') or '').strip() or None)
    for c in data['customers']:
        c.pop('dt', None)
    return render_template('admin/ads.html', data=data, kinds=AA.KINDS, ORGANIC=AA.ORGANIC)


def _campaign_from_form(c):
    c.name = (request.form.get('name') or '').strip()[:200] or 'פרסום'
    c.kind = (request.form.get('kind') or '').strip()[:40] or None
    c.start_date = _parse_day(request.form.get('start_date')) or c.start_date or datetime.utcnow().date()
    try:
        c.days = max(1, min(365, int(request.form.get('days') or 14)))
    except ValueError:
        c.days = 14
    try:
        cost = (request.form.get('cost') or '').replace(',', '').replace('₪', '').strip()
        c.cost = round(float(cost), 2) if cost else None
    except ValueError:
        c.cost = None
    c.notes = (request.form.get('notes') or '').strip() or None


@admin_bp.route('/ads/campaigns', methods=['POST'])
@login_required
def ads_campaign_add():
    from models import AdCampaign
    c = AdCampaign()
    _campaign_from_form(c)
    db.session.add(c)
    db.session.commit()
    flash(f'הפרסום "{c.name}" נוסף - הלקוחות שהצטרפו בחלון שלו שויכו אליו (משוער)')
    return redirect(request.form.get('next') or url_for('admin.ads'))


@admin_bp.route('/ads/campaigns/<int:cid>', methods=['POST'])
@login_required
def ads_campaign_edit(cid):
    from models import AdCampaign
    c = AdCampaign.query.get_or_404(cid)
    _campaign_from_form(c)
    db.session.commit()
    flash(f'הפרסום "{c.name}" עודכן')
    return redirect(request.form.get('next') or url_for('admin.ads'))


@admin_bp.route('/ads/campaigns/<int:cid>/delete', methods=['POST'])
@login_required
def ads_campaign_delete(cid):
    from models import AdCampaign
    c = AdCampaign.query.get_or_404(cid)
    # לקוחות ששויכו אליו ידנית - חוזרים לשיוך המשוער
    Customer.query.filter_by(ad_campaign_id=cid).update({'ad_campaign_id': None, 'ad_manual': False})
    name = c.name
    db.session.delete(c)
    db.session.commit()
    flash(f'הפרסום "{name}" נמחק')
    return redirect(request.form.get('next') or url_for('admin.ads'))


@admin_bp.route('/customers/<int:id>/ad-source', methods=['POST'])
@login_required
def customer_ad_source(id):
    from models import AdCampaign
    customer = Customer.query.get_or_404(id)
    v = (request.form.get('source') or 'auto').strip()
    if v == 'auto':
        customer.ad_manual, customer.ad_campaign_id = False, None
    elif v == 'organic':
        customer.ad_manual, customer.ad_campaign_id = True, None
    else:
        try:
            camp = AdCampaign.query.get(int(v))
        except ValueError:
            camp = None
        if camp:
            customer.ad_manual, customer.ad_campaign_id = True, camp.id
    db.session.commit()
    flash('מקור הלקוח עודכן')
    return redirect(url_for('admin.customer_detail', id=id))


@admin_bp.route('/ads/export')
@login_required
def ads_export():
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from services import ads_analytics as AA
    data = AA.build(_parse_day(request.args.get('from')), _parse_day(request.args.get('to')),
                    (request.args.get('kind') or '').strip() or None)
    src = (request.args.get('source') or '').strip()
    rows = [c for c in data['customers'] if not src or str(c['source']) == src]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'לקוחות לפי מקור'
    ws.sheet_view.rightToLeft = True
    head = ['מזהה', 'טלפון', 'שם', 'תאריך הצטרפות', 'יום', 'שעה', 'מקור', 'סוג פרסום', 'שיוך',
            'הקלטות', 'מספר טעינות', 'שולם סה"כ ₪', 'שולם ב-30 יום ₪', 'שולם ב-90 יום ₪', 'טעינה ראשונה']
    ws.append(head)
    for cell in ws[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill(start_color='F97316', end_color='F97316', fill_type='solid')
        cell.alignment = Alignment(horizontal='center')
    for c in rows:
        ws.append([c['id'], c['phone'], c['name'], c['dt'].strftime('%d/%m/%Y'), AA.WEEKDAYS[c['weekday']],
                   c['dt'].strftime('%H:%M'), c['source_name'], c['kind'], 'ידני' if c['manual'] else 'משוער',
                   c['recs'], c['pay_count'], c['paid_total'], c['rev30'], c['rev90'], c['first_pay']])
    ws2 = wb.create_sheet('השוואת פרסומים')
    ws2.sheet_view.rightToLeft = True
    ws2.append(['פרסום', 'סוג', 'התחלה', 'ימים', 'עלות ₪', 'לקוחות', 'מעל הבסיס', 'משלמים', '% משלמים',
                'הכנסה 30 ₪', 'הכנסה 60 ₪', 'הכנסה 90 ₪', 'עלות ללקוח ₪', 'עלות למשלם ₪', 'החזר השקעה % (90 יום)'])
    for cell in ws2[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill(start_color='F97316', end_color='F97316', fill_type='solid')
    for g in data['comparison']:
        ws2.append([g['name'], g['kind'], g['start'], g['days'], g['cost'], g['customers'], g['extra'], g['paying'],
                    g['paying_pct'], g['rev30'], g['rev60'], g['rev90'], g['cpc'], g['cpp'], g['roi']])
    for w in (ws, ws2):
        for col in w.columns:
            w.column_dimensions[col[0].column_letter].width = max(12, min(40, max(len(str(x.value or '')) for x in col) + 2))
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return send_file(out, as_attachment=True, download_name=f'ads_{data["from"]}_{data["to"]}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ───────────────────────── מרשם כתובות מייל ─────────────────────────

@admin_bp.route('/emails')
@login_required
def email_registry():
    from services import email_registry as ER
    st = request.args.get('status') or ''
    q = (request.args.get('q') or '').strip()
    all_rows = ER.rows()
    counts = {k: sum(1 for r in all_rows if r['status'] == k) for k in ('delivered', 'unknown', 'bounced')}
    rows = [r for r in all_rows if (not st or r['status'] == st)]
    if q:
        rows = [r for r in rows if q.lower() in (r['email'] + ' ' + ' '.join(o['name'] + ' ' + o['phone'] for o in r['owners'])).lower()]
    hook = request.url_root.rstrip('/').replace('http://', 'https://') + '/api/sendgrid/events/' + ER.webhook_token()
    from models import Settings
    last = Settings.query.filter_by(key='email_registry_last_sync').first()
    bf = Settings.query.filter_by(key='email_bounce_backfill').first()
    return render_template('admin/email_registry.html', rows=rows[:500], total=len(rows), counts=counts,
                           all_count=len(all_rows), st=st, q=q, hook=hook, last_sync=last.value if last else '',
                           backfill_at=bf.value if bf else '')


def _callers_query(q='', sort=''):
    """מתקשרים: רשומות שנוצרו רק כי התקשרו, ועוד לא עשו שום פעולה. עם סיכום החיוגים מ-call_logs."""
    from models import CallLog
    calls = db.session.query(
        CallLog.phone.label('phone'), func.count(CallLog.id).label('n'),
        func.min(CallLog.started_at).label('first'), func.max(CallLog.started_at).label('last'),
        func.coalesce(func.sum(CallLog.duration_seconds), 0).label('secs')).group_by(CallLog.phone).subquery()
    query = db.session.query(Customer, calls.c.n, calls.c.first, calls.c.last, calls.c.secs) \
        .outerjoin(calls, calls.c.phone == Customer.phone) \
        .filter(Customer.activated_at.is_(None))
    if q:
        query = query.filter(Customer.phone.contains(q))
    order = {'calls': [func.coalesce(calls.c.n, 0).desc()], 'secs': [func.coalesce(calls.c.secs, 0).desc()],
             'first': [Customer.created_at.asc()]}.get(sort)
    return query.order_by(*(order or [func.coalesce(calls.c.last, Customer.created_at).desc()]))


@admin_bp.route('/callers')
@login_required
def callers():
    """לשונית "מתקשרים" בדף המיילים - מי שהתקשר ולא עשה שום פעולה (לקוחות פוטנציאליים)."""
    from services.customer_activity import activate_pending
    activate_pending()
    q = (request.args.get('q') or '').strip()
    sort = request.args.get('sort') or ''
    page = request.args.get('page', 1, type=int)
    pg = _callers_query(q, sort).paginate(page=page, per_page=100, error_out=False)
    return render_template('admin/callers.html', pg=pg, q=q, sort=sort)


@admin_bp.route('/callers/action', methods=['POST'])
@login_required
def callers_action():
    from services.customer_activity import mark_active
    ids = [int(x) for x in request.form.getlist('ids') if str(x).isdigit()]
    act = request.form.get('act')
    back = request.form.get('next') or url_for('admin.callers')
    if not back.startswith('/admin/'):
        back = url_for('admin.callers')
    rows = Customer.query.filter(Customer.id.in_(ids), Customer.activated_at.is_(None)).all() if ids else []
    if not rows:
        flash('לא נבחרו מתקשרים')
        return redirect(back)
    if act == 'activate':
        for c in rows:
            mark_active(c, "הועבר ללקוחות ידנית ע\"י המנהל")
        db.session.commit()
        flash(f'✔ {len(rows)} מתקשרים הועברו ללקוחות')
    elif act == 'delete':
        from services.customer_delete import delete_customer
        for cid in [c.id for c in rows]:
            delete_customer(Customer.query.get(cid))
        db.session.commit()
        flash(f'✔ {len(rows)} מתקשרים נמחקו (גם היסטוריית החיוגים שלהם נשארת בדוח השיחות)')
    else:
        flash('פעולה לא מוכרת')
    return redirect(back)


@admin_bp.route('/callers/export')
@login_required
def callers_export():
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from zoneinfo import ZoneInfo
    il, utc = ZoneInfo('Asia/Jerusalem'), ZoneInfo('UTC')
    q = (request.args.get('q') or '').strip()
    ids = [int(x) for x in request.args.getlist('ids') if str(x).isdigit()]
    query = _callers_query(q, request.args.get('sort') or '')
    if ids:
        query = query.filter(Customer.id.in_(ids))
    wb = Workbook()
    ws = wb.active
    ws.title = 'מתקשרים'
    ws.sheet_view.rightToLeft = True
    ws.append(['טלפון', 'חיוגים', 'חיוג ראשון', 'חיוג אחרון', 'סך זמן שיחה (דקות)', 'נוצר'])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    f = lambda d: d.replace(tzinfo=utc).astimezone(il).strftime('%d/%m/%Y %H:%M') if d else ''
    for c, n, first, last, secs in query.limit(50000):
        ws.append([c.phone, n or 0, f(first), f(last), round((secs or 0) / 60, 1), f(c.created_at)])
    for col, w in zip('ABCDEF', (14, 8, 18, 18, 18, 18)):
        ws.column_dimensions[col].width = w
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return send_file(out, as_attachment=True, download_name='callers.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@admin_bp.route('/emails/sync', methods=['POST'])
@login_required
def email_registry_sync():
    from services import email_registry as ER
    from models import Settings
    n, err = ER.sync_suppressions()
    if err:
        flash(f'⚠ הבדיקה מול SendGrid לא הושלמה: {err}' + (f' (עודכנו {n} לפני התקלה)' if n else ''))
    else:
        row = Settings.query.filter_by(key='email_registry_last_sync').first()
        from zoneinfo import ZoneInfo
        val = datetime.now(ZoneInfo('Asia/Jerusalem')).strftime('%d/%m/%Y %H:%M')
        if row:
            row.value = val
        else:
            db.session.add(Settings(key='email_registry_last_sync', value=val))
        db.session.commit()
        flash(f'✔ נבדק מול רשימות הדחייה של SendGrid - {n} כתובות סומנו כנדחות')
    return redirect(url_for('admin.email_registry'))


@admin_bp.route('/emails/backfill-notices', methods=['POST'])
@login_required
def email_registry_backfill():
    from services import email_registry as ER
    from models import Settings
    made, skipped = ER.backfill_bounce_notices()
    row = Settings.query.filter_by(key='email_bounce_backfill').first()
    from zoneinfo import ZoneInfo
    val = datetime.now(ZoneInfo('Asia/Jerusalem')).strftime('%d/%m/%Y %H:%M')
    if row:
        row.value = val
    else:
        db.session.add(Settings(key='email_bounce_backfill', value=val))
    db.session.commit()
    flash(f'✔ נוצרו {made} הודעות ב"הודעות למנהל" על כתובות שנדחו ועדיין בשימוש'
          + (f' · {skipped} כתובות דולגו כי הבעלים כבר החליפו לכתובת אחרת' if skipped else ''))
    return redirect(url_for('admin.email_registry'))


@admin_bp.route('/emails/export')
@login_required
def email_registry_export():
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from services import email_registry as ER
    all_rows = ER.rows()
    wb = openpyxl.Workbook()
    head = ['כתובת מייל', 'שם', 'טלפון', 'סוג', 'מצב', 'מיילים שנמסרו', 'מסירה אחרונה', 'נשלח בעבר (לפני המעקב)', 'סיבת דחייה',
            'הודעת השרת (מקור)']
    sheets = [('אומתו - מייל נמסר', 'delivered', '16A34A'), ('טרם אומתו', 'unknown', '64748B'), ('נדחו', 'bounced', 'DC2626')]
    first = True
    for title, st, color in sheets:
        ws = wb.active if first else wb.create_sheet()
        first = False
        ws.title = title
        ws.sheet_view.rightToLeft = True
        ws.append(head)
        for cell in ws[1]:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill(start_color=color, end_color=color, fill_type='solid')
            cell.alignment = Alignment(horizontal='center')
        for r in (x for x in all_rows if x['status'] == st):
            for o in r['owners']:          # שורה לכל בעלים (כתובת אחת יכולה להיות של כמה לקוחות)
                ws.append([r['email'], o['name'], o['phone'], o['type'], r['status_name'], r['delivered_count'],
                           r['last_delivered_at'].strftime('%d/%m/%Y') if r['last_delivered_at'] else '',
                           'כן' if r['sent_before'] else '', r['reason_he'], r['bounce_reason']])
        for col in ws.columns:
            ws.column_dimensions[col[0].column_letter].width = max(10, min(45, max(len(str(c.value or '')) for c in col) + 2))
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return send_file(out, as_attachment=True, download_name=f'emails_{datetime.utcnow():%Y-%m-%d}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ───────────────────────── היסטוריית משימות ועריכה ─────────────────────────

@admin_bp.route('/tasks/history')
@login_required
def admin_tasks_history():
    """כל המשימות (פתוחות, שבוצעו ושבוטלו) - חיפוש, סינון ודפדוף. לחיצה על משימה פותחת עריכה."""
    from services import admin_tasks as AT
    from models import AdminTask, AdminTaskLink
    from sqlalchemy import or_
    q = (request.args.get('q') or '').strip()
    st = request.args.get('status') or ''
    cat = request.args.get('cat') or ''
    try:
        page = max(1, int(request.args.get('page') or 1))
    except ValueError:
        page = 1
    qry = AdminTask.query
    if st in ('open', 'done', 'cancelled'):
        qry = qry.filter(AdminTask.status == st)
    if cat in AT.CAT_COLOR:
        qry = qry.filter(AdminTask.category == cat)
    if q:
        like = f'%{q}%'
        cids = [c.id for c in Customer.query.filter(or_(Customer.phone.ilike(like), Customer.name.ilike(like))).limit(200).all()]
        link_tids = [t for (t,) in db.session.query(AdminTaskLink.task_id).filter(
            or_(AdminTaskLink.phone.ilike(like), AdminTaskLink.label.ilike(like),
                AdminTaskLink.customer_id.in_(cids or [-1]))).distinct().all()]
        qry = qry.filter(or_(AdminTask.title.ilike(like), AdminTask.details.ilike(like), AdminTask.done_note.ilike(like),
                             AdminTask.customer_id.in_(cids or [-1]), AdminTask.id.in_(link_tids or [-1])))
    per = 40
    total = qry.count()
    tasks = (qry.order_by(func.coalesce(AdminTask.done_at, AdminTask.due_at, AdminTask.created_at).desc(), AdminTask.id.desc())
             .offset((page - 1) * per).limit(per).all())
    ids = [t.id for t in tasks]
    links = dict(db.session.query(AdminTaskLink.task_id, func.count()).filter(AdminTaskLink.task_id.in_(ids or [-1]))
                 .group_by(AdminTaskLink.task_id).all())
    cust = {c.id: c for c in Customer.query.filter(Customer.id.in_([t.customer_id for t in tasks if t.customer_id] or [-1])).all()}
    return render_template('admin/tasks_history.html', tasks=tasks, total=total, page=page, pages=max(1, -(-total // per)),
                           q=q, st=st, cat=cat, links=links, cust=cust, to_local=AT.to_local, interval_label=AT.interval_label,
                           categories=AT.CATEGORIES, cat_color=AT.CAT_COLOR, cat_name=AT.CAT_NAME)


@admin_bp.route('/tasks/<int:tid>')
@login_required
def admin_task_edit(tid):
    from services import admin_tasks as AT
    from models import AdminTask
    t = AdminTask.query.get_or_404(tid)
    c = Customer.query.get(t.customer_id) if t.customer_id else None
    loc = AT.to_local(t.due_at)
    return render_template('admin/task_edit.html', t=t, customer=c, links=AT.links_payload(t.id),
                           due_value=loc.strftime('%Y-%m-%dT%H:%M') if loc else '', to_local=AT.to_local,
                           intervals=AT.INTERVALS, categories=AT.CATEGORIES, interval_label=AT.interval_label)


@admin_bp.route('/tasks/<int:tid>/edit', methods=['POST'])
@login_required
def admin_task_save(tid):
    """עריכת משימה (גם ישנה): כותרת, פירוט, צבע, לקוח, מועד או תזכורת חוזרת.
    action=reopen - פותח מחדש משימה שבוצעה/בוטלה; action=duplicate - משימה חדשה זהה (עם ההודעות שצורפו)."""
    from services import admin_tasks as AT
    from models import AdminTask, AdminTaskLink
    t = AdminTask.query.get_or_404(tid)
    f = request.form
    action = f.get('action') or 'save'
    title = (f.get('title') or '').strip()[:200]
    if not title:
        flash('⚠ חובה לכתוב את המשימה')
        return redirect(url_for('admin.admin_task_edit', tid=tid))
    phone = re.sub(r'\D', '', f.get('customer_phone') or '')
    cid = None
    if phone:
        cust = Customer.query.filter_by(phone=phone).first()
        if not cust:
            flash(f'⚠ לא נמצא לקוח עם הטלפון {phone} - שאר השינויים לא נשמרו')
            return redirect(url_for('admin.admin_task_edit', tid=tid))
        cid = cust.id
    kind = 'reminder' if f.get('kind') == 'reminder' else 'scheduled'
    due_local = None
    if kind == 'scheduled':
        try:
            due_local = datetime.strptime(f.get('due') or '', '%Y-%m-%dT%H:%M')
        except ValueError:
            flash('⚠ במשימה עם מועד חובה לבחור תאריך ושעה')
            return redirect(url_for('admin.admin_task_edit', tid=tid))
    try:
        interval = max(5, int(f.get('interval') or AT.DEFAULT_PHONE_INTERVAL))
    except ValueError:
        interval = AT.DEFAULT_PHONE_INTERVAL
    cat = f.get('category') if f.get('category') in AT.CAT_COLOR else (t.category or 'general')
    details = (f.get('details') or '').strip() or None

    target = t
    if action == 'duplicate':
        target = AdminTask(source='web', created_at=datetime.utcnow())
        db.session.add(target)
    target.title, target.details, target.category, target.customer_id = title, details, cat, cid
    old_due, old_kind, old_interval = t.due_at, t.kind, t.interval_minutes
    target.kind = kind
    if kind == 'scheduled':
        target.due_at = AT.to_utc(due_local)
        target.interval_minutes = None
        target.next_remind_at = None
    else:
        target.interval_minutes = interval
        if action == 'duplicate' or old_kind != 'reminder' or old_interval != interval or t.status != 'open' or action == 'reopen':
            target.next_remind_at = datetime.utcnow() + timedelta(minutes=interval)
        target.due_at = None
    # מועד שהשתנה - שוב יקפוץ (וצינתוק חדש)
    if action == 'duplicate' or target.due_at != old_due or target.kind != old_kind:
        target.notified_at = None
    if action in ('reopen', 'duplicate'):
        target.status = 'open'
        target.done_at = None
        if action == 'duplicate':
            target.done_note = None
    db.session.flush()
    if action == 'duplicate':
        for l in AdminTaskLink.query.filter_by(task_id=t.id).all():
            db.session.add(AdminTaskLink(task_id=target.id, kind=l.kind, ref_id=l.ref_id, customer_id=l.customer_id,
                                         phone=l.phone, label=l.label, url=l.url))
    db.session.commit()
    flash({'reopen': '✔ המשימה נפתחה מחדש', 'duplicate': '✔ נוצרה משימה חדשה זהה'}.get(action, '✔ נשמר'))
    return redirect(url_for('admin.admin_task_edit', tid=target.id))


@admin_bp.route('/emails/add', methods=['POST'])
@login_required
def email_registry_add():
    from services import email_registry as ER
    r, err = ER.add_manual(request.form.get('email'), request.form.get('name'), request.form.get('phone'),
                           request.form.get('note'))
    flash(f'⚠ {err}' if err else f'✔ הכתובת {r.email} נוספה - תסומן "אומתה" כשיימסר אליה מייל')
    return redirect(url_for('admin.email_registry', q=r.email if r else ''))


@admin_bp.route('/emails/<path:email>/remove-manual', methods=['POST'])
@login_required
def email_registry_remove_manual(email):
    """מסיר כתובת שנוספה ידנית (אם יש לה אישורי מסירה - המצב נשמר, רק הפרטים הידניים יורדים)."""
    from models import EmailAddress
    r = EmailAddress.query.filter_by(email=(email or '').lower()).first_or_404()
    if not r.manual:
        flash('⚠ אפשר להסיר רק כתובת שנוספה ידנית')
    elif not r.delivered_count and r.status == 'unknown':
        db.session.delete(r)
        flash('✔ הכתובת הוסרה')
    else:
        r.manual, r.name, r.phone, r.note = False, None, None, None
        flash('✔ הפרטים הידניים הוסרו')
    db.session.commit()
    return redirect(url_for('admin.email_registry'))


@admin_bp.route('/tasks/<int:tid>/add-person', methods=['POST'])
@login_required
def admin_task_add_person(tid):
    """הוספה ידנית של לקוח למשימה (לפי טלפון). טלפון שלא קיים במערכת נשמר כ"איש קשר" עם השם שנכתב."""
    from services import admin_tasks as AT
    from models import AdminTask, AdminTaskLink
    t = AdminTask.query.get_or_404(tid)
    phone = re.sub(r'\D', '', request.form.get('phone') or '')
    name = (request.form.get('name') or '').strip()[:120]
    note = (request.form.get('note') or '').strip()[:200]
    back = url_for('admin.admin_task_edit', tid=tid)
    if len(phone) < 7:
        flash('⚠ כתוב מספר טלפון')
        return redirect(back)
    c = Customer.query.filter_by(phone=phone).first()
    if c:
        AT.link_item(t, 'customer', c.id, customer_id=c.id, phone=phone, label=note or 'נוסף ידנית',
                     url=f'/admin/customers/{c.id}')
        flash(f'✔ {c.name or phone} נוסף למשימה')
    else:
        n = (db.session.query(func.max(AdminTaskLink.ref_id)).filter_by(task_id=tid, kind='manual').scalar() or 0) + 1
        AT.link_item(t, 'manual', n, phone=phone, label=(name + (' - ' if name and note else '') + note) or 'נוסף ידנית')
        flash(f'✔ {name or phone} נוסף למשימה (לא נמצא לקוח עם הטלפון הזה - נשמר כאיש קשר)')
    return redirect(back)


# ───────────────────────── חיוגים של לקוח למערכת ─────────────────────────

def _customer_phones(customer):
    from models import CustomerPhone
    phones = {customer.phone} if customer.phone else set()
    phones |= {p.phone for p in CustomerPhone.query.filter_by(customer_id=customer.id).all() if p.phone}
    return phones


def _customer_calls_query(customer):
    """כל השיחות של הלקוח למערכת (מהמספר הראשי ומהטלפונים הנוספים) - מ-call_logs, שנרשם מאז ומעולם."""
    from models import CallLog
    phones = list(_customer_phones(customer)) or ['-']
    return CallLog.query.filter(CallLog.phone.in_(phones))


@admin_bp.route('/customers/<int:id>/calls')
@login_required
def customer_calls(id):
    """כרטיס "חיוגים למערכת" בכרטיס הלקוח - נטען רק כשפותחים אותו."""
    from models import CallLog
    customer = Customer.query.get_or_404(id)
    q = _customer_calls_query(customer)
    total = q.count()
    agg = q.with_entities(func.sum(CallLog.duration_seconds), func.min(CallLog.started_at), func.max(CallLog.started_at),
                          func.count(CallLog.duration_seconds)).first()
    show_all = request.args.get('all') == '1'
    calls = q.order_by(CallLog.started_at.desc()).limit(None if show_all else 200).all()
    recs = {}
    ids = [c.call_id for c in calls if c.call_id]
    if ids:
        for r in Recording.query.filter(Recording.call_id.in_(ids)).with_entities(Recording.call_id, Recording.id).all():
            recs[r[0]] = r[1]
    multi = len(_customer_phones(customer)) > 1
    from zoneinfo import ZoneInfo
    days = ['שני', 'שלישי', 'רביעי', 'חמישי', 'שישי', 'שבת', 'ראשון']
    il = ZoneInfo('Asia/Jerusalem')
    wd = {c.id: days[c.started_at.replace(tzinfo=ZoneInfo('UTC')).astimezone(il).weekday()] for c in calls if c.started_at}
    return render_template('admin/_customer_calls.html', customer=customer, calls=calls, total=total, wd=wd,
                           total_seconds=agg[0] or 0, first_at=agg[1], last_at=agg[2], timed=agg[3] or 0, recs=recs,
                           show_all=show_all, multi=multi)


# ───────────────────────── ייבוא שיחות מיומני ימות ─────────────────────────

@admin_bp.route('/calls-import')
@login_required
def calls_import():
    """השלמת יומן השיחות מימות: רשימת קבצי יומן -> תצוגה מקדימה (איך הכלי הבין את השורות) -> ייבוא."""
    from services import yemot_calls_import as YI
    path = request.args.get('path') or '/Log'
    if not re.fullmatch(r'/[\w\-/. ]*', path):
        path = '/Log'
    f = request.args.get('file') or ''
    pv = err = None
    dirs, files, lerr = YI.list_dir(path)
    if f and re.fullmatch(r'[\w\-. ]+', f):
        try:
            pv = YI.preview(f'{path.rstrip("/")}/{f}')
        except Exception as e:
            err = f'קריאת הקובץ נכשלה: {type(e).__name__}: {str(e)[:200]}'
    return render_template('admin/calls_import.html', path=path, dirs=dirs, files=files, list_err=lerr,
                           file=f, pv=pv, err=err)


@admin_bp.route('/calls-import/run', methods=['POST'])
@login_required
def calls_import_run():
    from services import yemot_calls_import as YI
    path = request.form.get('path') or ''
    if not re.fullmatch(r'/[\w\-/. ]+', path):
        flash('⚠ קובץ לא תקין')
        return redirect(url_for('admin.calls_import'))
    def day(v):
        try:
            return datetime.strptime(v, '%Y-%m-%d')
        except (TypeError, ValueError):
            return None
    since = day(request.form.get('since'))
    until = day(request.form.get('until'))
    if until:
        until = until + timedelta(days=1) - timedelta(seconds=1)
    try:
        added, existed, bad = YI.import_file(path, since, until)
    except Exception as e:
        db.session.rollback()
        flash(f'⚠ הייבוא נכשל: {type(e).__name__}: {str(e)[:200]}')
        return redirect(url_for('admin.calls_import'))
    flash(f'✔ יובאו {added} שיחות' + (f' · {existed} כבר היו (לא נכפלו)' if existed else '')
          + (f' · {bad} שורות לא הובנו' if bad else ''))
    d, _, fname = path.rpartition('/')
    return redirect(url_for('admin.calls_import', path=d or '/', file=fname))



# ---------------------------------------------------------------- נוסחי מיילים ללקוחות
@admin_bp.route('/email-templates')
@login_required
def email_templates():
    """כל סוגי המיילים שנשלחים ללקוחות, לפי לשוניות - עריכת הנושא והגוף (services/email_templates.py)."""
    from services import email_templates as ET
    return render_template('admin/email_templates.html', tabs=ET.TABS, data=ET.to_json())


@admin_bp.route('/email-templates/<key>', methods=['POST'])
@login_required
def email_template_save(key):
    from services import email_templates as ET
    if key not in ET.TEMPLATES:
        return jsonify({'ok': False, 'error': 'לא קיים'}), 404
    d = request.get_json(silent=True) or {}
    subject, body = (d.get('subject') or '').strip(), (d.get('body') or '').replace('\r\n', '\n')
    if not subject or not body.strip():
        return jsonify({'ok': False, 'error': 'הנושא והגוף לא יכולים להיות ריקים'}), 400
    t = ET.TEMPLATES[key]
    if subject == t['subject'] and body.strip('\n') == t['body']:
        ET.reset(key)
        return jsonify({'ok': True, 'edited': False})
    ET.save(key, subject[:500], body[:50000])
    return jsonify({'ok': True, 'edited': True})


@admin_bp.route('/email-templates/<key>/reset', methods=['POST'])
@login_required
def email_template_reset(key):
    from services import email_templates as ET
    if key not in ET.TEMPLATES:
        return jsonify({'ok': False}), 404
    ET.reset(key)
    t = ET.TEMPLATES[key]
    return jsonify({'ok': True, 'subject': t['subject'], 'body': t['body']})


@admin_bp.route('/email-templates/<key>/preview', methods=['POST'])
@login_required
def email_template_preview(key):
    from services import email_templates as ET
    if key not in ET.TEMPLATES:
        return jsonify({'ok': False}), 404
    d = request.get_json(silent=True) or {}
    try:
        subject, html = ET.sample(key, d.get('subject') or '', d.get('body') or '')
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    return jsonify({'ok': True, 'subject': subject, 'html': html})



@admin_bp.route('/recordings/<int:id>/summary', methods=['POST'])
@login_required
def recording_summary(id):
    """כפתור בכרטיס ההקלטה: יצירת סיכום AI (בחיוב / בחינם) ושליחה ללקוח, או שליחה חוזרת של סיכום קיים."""
    from services import ai_summary as AS
    rec = Recording.query.get_or_404(id)
    customer = rec.customer
    to = (request.form.get('to') or '').strip() or (rec.delivered_to if rec.delivery_method == 'email' else '') \
        or (customer.email if customer else '')
    if rec.summary and rec.summary.strip():
        if to and '@' in to:
            AS.send_summary_email(rec, customer, to)
            flash(f'✔ הסיכום נשלח שוב ל-{to}')
        return redirect(url_for('admin.recording_detail', id=id))
    if not (rec.transcript or '').strip():
        flash('⚠ אין תמלול להקלטה - אי אפשר לסכם')
        return redirect(url_for('admin.recording_detail', id=id))
    charge = request.form.get('charge') == '1'
    if charge and customer and (customer.balance or 0) < AS.cost(customer, rec.duration_seconds) - 1e-9:
        flash('⚠ אין ללקוח מספיק יתרה לסיכום')
        return redirect(url_for('admin.recording_detail', id=id))
    AS.request_async(rec.id, charge=charge, note='' if charge else '', to=to if '@' in (to or '') else None)
    flash('✨ הסיכום נוצר ברקע ויישלח ללקוח למייל' + (f' ({to})' if to else '') + (' - בחיוב' if charge else ' - בחינם') +
          '. רעננו בעוד כחצי דקה כדי לראות אותו כאן.')
    return redirect(url_for('admin.recording_detail', id=id))
