import os

UPLOAD_LIMIT_MB = 150      # גודל מקסימלי לבקשה אחת (קובץ אחד בהעלאות). מעבר - הודעה מסבירה (413)
import logging
from flask import Flask, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from werkzeug.middleware.proxy_fix import ProxyFix
db = SQLAlchemy()
login_manager = LoginManager()
def create_app():
    app = Flask(__name__)

    # האפליקציה רצה מאחורי Reverse Proxy (Railway/וכו') שמסיים את ה-HTTPS
    # ומדבר עם התהליך שלנו פנימית ב-HTTP רגיל. בלי ProxyFix, כל דבר שמסתמך
    # על הכתובת הנוכחית (request.url_root, url_for(..., _external=True)) -
    # למשל כתובת ה-CallBack שנשלחת לנדרים פלוס, או ה-redirect_uri של כניסת
    # Google - "יחשוב" בטעות שהאתר רץ ב-http:// ולא ב-https://. נדרים פלוס
    # דורשים https לכתובת ה-Webhook/CallBack שלהם - כתובת http שגויה בשקט
    # היא הסבר סביר מאוד לכך שהם "לא יודעים לאן לשלוח" עדכון תשלום.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'change-this')  # נקבע סופית ב-init_security (מפתח חזק)
    database_url = os.environ.get('DATABASE_URL', 'sqlite:///transcription.db')
    if database_url.startswith('postgres://'):
        database_url = database_url.replace('postgres://', 'postgresql://', 1)
    # בוחרים דרייבר PostgreSQL במפורש (psycopg2, שנמצא ב-requirements.txt).
    # בלי זה כתובת רגילה "postgresql://" נפתרת לדרייבר ברירת המחדל של גרסת
    # SQLAlchemy שמותקנת - ובגרסה 2.1 ברירת המחדל התחלפה ל-psycopg (גרסה 3),
    # שאינה מותקנת, והאפליקציה קורסת בעלייה עם "No module named 'psycopg'"
    # (קרה ב-Railway אחרי בנייה מחדש, כי requirements.txt לא מקבע גרסאות).
    # כתובת שהוגדרה במפורש עם +psycopg נשארת כמו שהיא רק אם psycopg מותקנת.
    try:
        import psycopg2  # noqa: F401
        have_psycopg2 = True
    except ImportError:
        have_psycopg2 = False
    if have_psycopg2:
        if database_url.startswith('postgresql://'):
            database_url = database_url.replace('postgresql://', 'postgresql+psycopg2://', 1)
        elif database_url.startswith('postgresql+psycopg://'):
            try:
                import psycopg  # noqa: F401
            except ImportError:
                database_url = database_url.replace('postgresql+psycopg://', 'postgresql+psycopg2://', 1)
    app.config['SQLALCHEMY_DATABASE_URI'] = database_url
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['MAX_CONTENT_LENGTH'] = UPLOAD_LIMIT_MB * 1024 * 1024
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_pre_ping': True,
    'pool_recycle': 1800,   # 30 דקות — מספיק לתמלולים ארוכים
    'pool_timeout': 30,
    'connect_args': {'connect_timeout': 10},
}
    
    app.config['PRICE_PER_30MIN'] = float(os.environ.get('PRICE_PER_30MIN', '5.0'))
    app.config['MIN_BALANCE'] = float(os.environ.get('MIN_BALANCE', '5.0'))
    
    app.config['OPENAI_API_KEY'] = os.environ.get('OPENAI_API_KEY', '')
    app.config['GMAIL_USER'] = os.environ.get('GMAIL_USER', '')
    app.config['GMAIL_APP_PASSWORD'] = os.environ.get('GMAIL_APP_PASSWORD', '')
    app.config['CARDCOM_TERMINAL'] = os.environ.get('CARDCOM_TERMINAL', '')
    app.config['CARDCOM_USERNAME'] = os.environ.get('CARDCOM_USERNAME', '')
    
    from services.security import init_security
    init_security(app)
    db.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = 'admin.login'
    
    from routes.ivr import ivr_bp
    from routes.admin import admin_bp
    from routes.payment import payment_bp
    from routes.api import api_bp
    from routes.email_inbound import email_bp
    from routes.institution import institution_bp
    from routes.institution_billing import institution_billing_bp
    from routes.institution_transcribe import institution_transcribe_bp
    from routes.institution_students import institution_students_bp
    from routes.recording_proxy import download_bp
    from routes.dictate import dictate_bp
    from routes.marketing import marketing_bp
    from routes.student_link import student_link_bp
    from routes.features import features_api

    app.register_blueprint(student_link_bp)
    app.register_blueprint(features_api, url_prefix='/api')
    app.register_blueprint(ivr_bp, url_prefix='/ivr')
    app.register_blueprint(admin_bp, url_prefix='/admin')

    from werkzeug.exceptions import RequestEntityTooLarge

    @app.errorhandler(RequestEntityTooLarge)
    def _too_large(_e):
        """קובץ גדול מהמגבלה: הסבר ברור במקום שגיאה כללית."""
        from flask import request as _rq, jsonify as _js, flash as _fl, redirect as _rd
        msg = (f'הקובץ גדול מדי - המגבלה היא {UPLOAD_LIMIT_MB}MB לקובץ. '
               'אפשר לכווץ אותו בכלי הכיווץ שבדף ההעלאה (רץ במחשב שלכם ומעלה לבד בסיום), '
               'או להעלות אותו ל-Google Drive / ג\'מבו מייל ולהדביק את הקישור.')
        wants_html = 'text/html' in (_rq.headers.get('Accept') or '') and not _rq.headers.get('X-Requested-With')
        if wants_html and _rq.referrer:
            _fl(msg)
            return _rd(_rq.referrer)
        return _js({'error': msg}), 413
    app.register_blueprint(payment_bp, url_prefix='/payment')
    app.register_blueprint(api_bp, url_prefix='/api')
    app.register_blueprint(email_bp, url_prefix='/api')
    from routes.email_events import email_events_bp
    app.register_blueprint(email_events_bp, url_prefix='/api')
    app.register_blueprint(institution_bp, url_prefix='/institution')
    app.register_blueprint(institution_billing_bp)
    app.register_blueprint(institution_transcribe_bp)
    app.register_blueprint(institution_students_bp)
    from routes.institution_portal import institution_portal_bp
    app.register_blueprint(institution_portal_bp)
    from routes.customer_portal import customer_bp
    app.register_blueprint(customer_bp)

    @app.context_processor
    def _limits_ctx():
        return {'upload_limit_mb': UPLOAD_LIMIT_MB}

    @app.context_processor
    def _portal_ctx():
        # תבניות משותפות לאזור המוסד ולאזור הלקוח (תמלול, כל התמלולים, דוחות) - P = קידומת הכתובות
        from flask import request as _rq
        if (_rq.path or '').startswith('/my'):
            from services.customer_auth import csrf_token
            return {'P': '/my', 'portal_base': 'customer/base.html', 'is_cust': True, 'csrf_token': csrf_token}
        return {'P': '/institution', 'portal_base': 'institution/base.html', 'is_cust': False}
    app.register_blueprint(download_bp)
    app.register_blueprint(dictate_bp, url_prefix='/admin/dictate')
    app.register_blueprint(marketing_bp, url_prefix='/admin/marketing')

    # מונע מהדפדפן/סינון (נטפרי) להמשיך להשתמש בגרסה ישנה של קבצי JS/CSS אחרי עדכון:
    # כל קישור לקובץ static מקבל ?v=<זמן עדכון הקובץ>, כך שקובץ שהתעדכן נטען מחדש אוטומטית.
    @app.url_defaults
    def _static_cache_bust(endpoint, values):
        if endpoint == 'static' and 'v' not in values and values.get('filename'):
            try:
                fp = os.path.join(app.static_folder, values['filename'])
                values['v'] = int(os.path.getmtime(fp))
            except OSError:
                pass

    @app.after_request
    def _static_revalidate(resp):
        from flask import request as _rq
        if (_rq.path or '').startswith(('/static/js/', '/static/css/')):
            resp.headers['Cache-Control'] = 'no-cache'   # תמיד בודקים מול השרת (304 אם לא השתנה)
        return resp

    # Route ציבורי לקבצי פקס זמניים
    @app.route('/static/fax_tmp/<filename>')
    def fax_file(filename):
        fax_dir = os.path.join(app.root_path, 'static', 'fax_tmp')
        return send_from_directory(fax_dir, filename)
    
    _install_request_timing(app)
    _install_gzip(app)

    with app.app_context():
        # כמה תהליכי שרת עולים יחד ומריצים את זה במקביל - נעילה במסד הנתונים כדי שרק אחד ייצור
        # טבלאות/יריץ מיגרציות בכל רגע (אחרת יצירה כפולה של טבלה חדשה מפילה תהליך בעלייה)
        lock = None
        try:
            if db.engine.dialect.name == 'postgresql':
                lock = db.engine.connect()
                lock.execute(db.text('SELECT pg_advisory_lock(7134491)'))
        except Exception:
            lock = None
        try:
            db.create_all()
            _migrate_db()
            _create_default_admin()
        finally:
            if lock is not None:
                try:
                    lock.execute(db.text('SELECT pg_advisory_unlock(7134491)'))
                    lock.close()
                except Exception:
                    pass

    # משיכת "הודעות לגבאי" מנדרים פלוס ברקע, בערך כל 10 דקות (services/nedarim_messages.py)
    try:
        from services import nedarim_messages
        nedarim_messages.start(app)
    except Exception as e:
        logging.getLogger(__name__).warning(f'nedarim messages: לא הופעל ({e})')

    # משימות / תזכורות - שליחה ברקע כשמגיע הזמן (services/tasks.py), בדיקה כל דקה
    try:
        from services import tasks as _tasks
        _tasks.start(app)
    except Exception as e:
        logging.getLogger(__name__).warning(f'tasks: לא הופעל ({e})')

    # מצב תחזוקה שהודלק לפני הפריסה - נכבה אוטומטית בעליית הגרסה החדשה (services/maintenance.py)
    try:
        from services import maintenance as _mt
        _mt.start(app)
    except Exception as e:
        logging.getLogger(__name__).warning(f'maintenance auto-off: לא הופעל ({e})')

    # התראה למנהל על הקלטות תקועות (services/stuck_watch.py), בדיקה כל 5 דקות
    try:
        from services import stuck_watch
        stuck_watch.start(app)
    except Exception as e:
        logging.getLogger(__name__).warning(f'stuck watch: לא הופעל ({e})')

    # פילטר להצגת זמן לפי אזור זמן ישראל - מטפל אוטומטית בשעון קיץ/חורף
    # (לא כמו hours=3 קבוע שהיה שגוי בחורף, כשישראל היא UTC+2 ולא UTC+3)
    from zoneinfo import ZoneInfo
    from datetime import timezone as _timezone

    def il_time(dt, fmt='%d/%m/%Y %H:%M'):
        if dt is None:
            return ''
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_timezone.utc)
        return dt.astimezone(ZoneInfo('Asia/Jerusalem')).strftime(fmt)

    app.jinja_env.filters['il_time'] = il_time

    # פילטר לחילוץ מספר ההקלטה האמיתי בימות מתוך rec_url
    # (rec_url לדוגמה: https://www.call2all.co.il/ym/api/DownloadFile?...&path=ivr2:/recordings/160.wav
    #  צריך להציג רק "160" - זה מה שמופיע בפועל בממשק ניהול הקבצים של ימות)
    import re as _re

    def yemot_rec_number(rec_url):
        if not rec_url:
            return None
        match = _re.search(r'recordings/(\d+)\.wav', rec_url)
        return match.group(1) if match else None

    app.jinja_env.filters['yemot_rec_number'] = yemot_rec_number

    from services.rec_status import status_info as _rec_status_info
    app.jinja_env.globals['rec_status'] = _rec_status_info

    # מספר הדקות שיחויבו עבור סבב הגהה (מעגל כלפי מעלה לדקה שלמה - ראה
    # routes/dictate.py._proofing_minutes_billed, אותו חישוב בדיוק, כאן
    # כפילטר לשימוש בתבניות כמו customer_detail.html).
    import math as _math

    def minutes_billed(seconds):
        if not seconds or seconds <= 0:
            return 0
        return int(_math.ceil(seconds / 60.0))

    app.jinja_env.filters['minutes_billed'] = minutes_billed

    logging.basicConfig(level=logging.INFO)
    try:
        from services import email_registry as _ER
        with app.app_context():
            _ER.install_listeners()     # כתובת מייל שנמחקת/משתנה - נשמרת קודם במרשם
    except Exception as _e:
        logging.getLogger(__name__).warning(f'email registry listeners not installed: {_e}')
    return app

def _install_request_timing(app):
    """מדידת מהירות לעמודי הניהול: כותרת Server-Timing (רואים בכלי המפתחים של הדפדפן)
    ושורה ביומן לכל עמוד שלקח יותר מ-0.4 שניות - כמה זמן ובכמה שאילתות למסד הנתונים."""
    import time
    from flask import g, request
    from sqlalchemy import event

    with app.app_context():
        engine = db.engine

    @event.listens_for(engine, 'before_cursor_execute')
    def _count_query(conn, cursor, statement, parameters, context, executemany):
        try:
            g._q_count = getattr(g, '_q_count', 0) + 1
        except RuntimeError:      # מחוץ לבקשה (תהליכי רקע)
            pass

    @app.before_request
    def _t_start():
        g._t0 = time.perf_counter()
        g._q_count = 0

    @app.after_request
    def _t_end(resp):
        try:
            ms = (time.perf_counter() - g._t0) * 1000
            q = getattr(g, '_q_count', 0)
            resp.headers['Server-Timing'] = f'app;dur={ms:.0f};desc="{q} queries"'
            if request.path.startswith('/admin') and ms > 400:
                logging.getLogger('timing').warning(f'SLOW {ms / 1000:.2f}s {q} queries {request.method} {request.path}')
                _record_slow(ms, q, request.method, request.full_path.rstrip('?'))
        except Exception:
            pass
        return resp


def _record_slow(ms, queries, method, path):
    """30 העמודים האיטיים האחרונים בממשק הניהול - נשמרים בהגדרות (slow_pages) ומוצגים בעמוד ההגדרות.
    נכתב ברקע, בחיבור נפרד - לא מאט את הבקשה עצמה."""
    import json
    import threading
    from datetime import datetime as _dt
    engine = db.engine          # בתוך הבקשה (בתהליכון אין הקשר אפליקציה)

    def _w():
        try:
            with engine.begin() as conn:
                row = conn.execute(db.text("SELECT value FROM settings WHERE key='slow_pages' FOR UPDATE")).fetchone()
                items = json.loads(row[0]) if row and row[0] else []
                from zoneinfo import ZoneInfo
                items.insert(0, {'at': _dt.now(ZoneInfo('Asia/Jerusalem')).strftime('%Y-%m-%d %H:%M:%S'), 'ms': int(ms), 'q': int(queries),
                                 'm': method, 'p': path[:200]})
                val = json.dumps(items[:30], ensure_ascii=False)
                if row:
                    conn.execute(db.text("UPDATE settings SET value=:v WHERE key='slow_pages'"), {'v': val})
                else:
                    conn.execute(db.text("INSERT INTO settings (key, value) VALUES ('slow_pages', :v)"), {'v': val})
        except Exception:
            pass
    threading.Thread(target=_w, daemon=True).start()


def _install_gzip(app):
    """דחיסת gzip לעמודים ולתשובות JSON (רק כשהדפדפן מבקש) - עמוד ניהול גדול יורד
    פי 5-10 קטן יותר, מה שמורגש בעיקר בכרטיס לקוח ובטבלאות ארוכות."""
    import gzip
    from flask import request

    @app.after_request
    def _gzip_response(resp):
        try:
            if (resp.direct_passthrough or resp.is_streamed or not (200 <= resp.status_code < 300)
                    or 'Content-Encoding' in resp.headers
                    or 'gzip' not in (request.headers.get('Accept-Encoding') or '')):
                return resp
            mt = resp.mimetype or ''
            if not (mt.startswith('text/') or mt in ('application/json', 'application/javascript')):
                return resp
            data = resp.get_data()
            if len(data) < 1500:
                return resp
            resp.set_data(gzip.compress(data, 5))
            resp.headers['Content-Encoding'] = 'gzip'
            vary = resp.headers.get('Vary')
            resp.headers['Vary'] = f'{vary}, Accept-Encoding' if vary else 'Accept-Encoding'
        except Exception:
            pass
        return resp


def _migrate_db():
    statements = [
        "ALTER TABLE customer_accounts ADD COLUMN IF NOT EXISTS phone_verified_at TIMESTAMP",
        # חשבונות ותיקים שכבר נכנסו (סיסמה / Google) - נחשבים מאומתים, כדי שלא יינעלו בעקבות שיטת הכניסה החדשה
        "UPDATE customer_accounts SET phone_verified_at = COALESCE(last_login_at, created_at, now()) "
        "WHERE phone_verified_at IS NULL AND (password_hash IS NOT NULL OR google_id IS NOT NULL)",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS transcription_tier VARCHAR(10) DEFAULT 'basic'",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS alefbot_job_id VARCHAR(100)",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS rec_url VARCHAR(500)",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS progress INTEGER",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS billing_unit INTEGER",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS source_filename VARCHAR(255)",
        # שדות סטטוס פקס (ימות המשיח) - שייכים ל-recordings, לא ל-customers
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS fax_campaign_id VARCHAR(64)",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS fax_status VARCHAR(32)",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS fax_status_note TEXT",
        "CREATE INDEX IF NOT EXISTS ix_recordings_fax_campaign_id ON recordings (fax_campaign_id)",
        "CREATE INDEX IF NOT EXISTS ix_recordings_customer_id ON recordings (customer_id)",
        "CREATE INDEX IF NOT EXISTS ix_transactions_customer_id ON transactions (customer_id)",
        # עמודות pending payment
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS transcription_tier VARCHAR(10)",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS language VARCHAR(10)",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS output_language VARCHAR(10)",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT NOW()",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS default_settings JSONB",
        # טבלת OCR
        """CREATE TABLE IF NOT EXISTS ocr_results (
                id SERIAL PRIMARY KEY,
                customer_id INTEGER REFERENCES customers(id),
                original_filename VARCHAR(255),
                original_file_path VARCHAR(512),
                ocr_text TEXT,
                char_count INTEGER DEFAULT 0,
                cost FLOAT DEFAULT 0.0,
                engine VARCHAR(20) DEFAULT 'gemini',
                status VARCHAR(20) DEFAULT 'completed',
                created_at TIMESTAMP DEFAULT NOW()
            )""",
        "CREATE INDEX IF NOT EXISTS ix_ocr_results_customer_id ON ocr_results (customer_id)",
        # עמודות pending payment עבור OCR
        "ALTER TABLE ocr_results ADD COLUMN IF NOT EXISTS delivered_to VARCHAR(255)",
        "ALTER TABLE ocr_results ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP",
        # ניקוי - עמודות פקס שנוספו בטעות ל-customers בעבר
        "ALTER TABLE customers DROP COLUMN IF EXISTS fax_campaign_id",
        "ALTER TABLE customers DROP COLUMN IF EXISTS fax_status",
        "ALTER TABLE customers DROP COLUMN IF EXISTS fax_status_note",
        # עמודת תמלול הודעות למנהל (שלוחה 9) - נוספה למודל ManagerMessage
        "ALTER TABLE manager_messages ADD COLUMN IF NOT EXISTS transcript TEXT",
        # עמודת שרשור (In-Reply-To) בהתכתבות לקוחות - נוספה למודל CustomerMessage
        "ALTER TABLE customer_messages ADD COLUMN IF NOT EXISTS message_id VARCHAR(255)",
        # שיוך הודעה לשיחה (ConversationThread) - נוסף כשעברנו מ"שרשור שטוח" ל"שיחות נפרדות"
        "ALTER TABLE customer_messages ADD COLUMN IF NOT EXISTS thread_id INTEGER REFERENCES conversation_threads(id)",
        # תיבה כללית - מיילים נכנסים שלא ניתן לשייך לאף לקוח (ראה models.GeneralInboxMessage)
        """CREATE TABLE IF NOT EXISTS general_inbox_messages (
                id SERIAL PRIMARY KEY,
                from_email VARCHAR(255) NOT NULL,
                subject VARCHAR(500),
                is_read BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT NOW()
            )""",
        "CREATE INDEX IF NOT EXISTS ix_general_inbox_messages_created_at ON general_inbox_messages (created_at)",
        "CREATE INDEX IF NOT EXISTS ix_general_inbox_messages_from_email ON general_inbox_messages (from_email)",
        "ALTER TABLE general_inbox_messages ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP DEFAULT NOW()",
        # שיחה דו-כיוונית בתיבה הכללית - הודעות בתוך שרשור (ראה models.InboxMessage)
        """CREATE TABLE IF NOT EXISTS inbox_messages (
                id SERIAL PRIMARY KEY,
                thread_id INTEGER NOT NULL REFERENCES general_inbox_messages(id),
                direction VARCHAR(10) NOT NULL,
                body TEXT NOT NULL,
                message_id VARCHAR(255),
                created_at TIMESTAMP DEFAULT NOW()
            )""",
        "CREATE INDEX IF NOT EXISTS ix_inbox_messages_thread_id ON inbox_messages (thread_id)",
        # (מיגרציית הנתונים החד-פעמית מעמודת body הישנה כבר רצה, והעמודה נמחקה - הוסרה מכאן)
        "ALTER TABLE general_inbox_messages DROP COLUMN IF EXISTS body",

        # ===== ניהול מוסד (תלמידים) =====
        """CREATE TABLE IF NOT EXISTS institutions (
                id SERIAL PRIMARY KEY,
                name VARCHAR(200) NOT NULL,
                email VARCHAR(200),
                phone VARCHAR(20),
                login_code VARCHAR(20),
                password_hash VARCHAR(256),
                google_id VARCHAR(100) UNIQUE,
                balance FLOAT DEFAULT 0.0,
                is_blocked BOOLEAN DEFAULT FALSE,
                max_usage_per_student FLOAT,
                allowed_hours_start VARCHAR(5),
                allowed_hours_end VARCHAR(5),
                notify_email VARCHAR(200),
                notify_fax VARCHAR(20),
                authorized_logins JSONB,
                card_last4 VARCHAR(4),
                nedarim_token VARCHAR(200),
                created_at TIMESTAMP DEFAULT NOW()
            )""",
        """CREATE TABLE IF NOT EXISTS institution_charge_logs (
                id SERIAL PRIMARY KEY,
                institution_id INTEGER NOT NULL REFERENCES institutions(id),
                amount FLOAT NOT NULL,
                status VARCHAR(20) DEFAULT 'pending',
                provider_ref VARCHAR(200),
                created_at TIMESTAMP DEFAULT NOW()
            )""",
        "CREATE INDEX IF NOT EXISTS ix_institution_charge_logs_institution_id ON institution_charge_logs (institution_id)",
        # customers.phone הפך לאופציונלי - "תלמיד" עשוי להיות מזוהה רק לפי
        # מספר תלמיד (student_number), בלי טלפון בכלל
        "ALTER TABLE customers ALTER COLUMN phone DROP NOT NULL",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS institution_id INTEGER REFERENCES institutions(id)",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS student_number VARCHAR(10) UNIQUE",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS student_display_name VARCHAR(100)",
        "CREATE INDEX IF NOT EXISTS ix_customers_institution_id ON customers (institution_id)",
        "CREATE INDEX IF NOT EXISTS ix_customers_student_number ON customers (student_number)",
        """CREATE TABLE IF NOT EXISTS institution_uploads (
                id SERIAL PRIMARY KEY,
                institution_id INTEGER NOT NULL REFERENCES institutions(id),
                original_filename VARCHAR(255),
                tier VARCHAR(20) DEFAULT 'gemini',
                status VARCHAR(20) DEFAULT 'processing',
                transcript TEXT,
                docx_filename VARCHAR(255),
                error_message TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )""",
        "CREATE INDEX IF NOT EXISTS ix_institution_uploads_institution_id ON institution_uploads (institution_id)",
        # הודעה למנהל: מקור ('ivr' ברירת מחדל, או 'institution_contact' לטופס
        # "צור קשר" בממשק ניהול מוסד - שאין לו rec_url בכלל)
        "ALTER TABLE manager_messages ADD COLUMN IF NOT EXISTS source VARCHAR(30) DEFAULT 'ivr'",
        # משך/עלות תמלול אד-הוק של המוסד עצמו (לשונית "יצירת תמלול")
        "ALTER TABLE institution_uploads ADD COLUMN IF NOT EXISTS duration_seconds INTEGER",
        "ALTER TABLE institution_uploads ADD COLUMN IF NOT EXISTS cost FLOAT",
        # מגבלת שימוש לתלמיד: יומית/שבועית בדקות, במקום מגבלת ₪ ישנה
        # (max_usage_per_student נשארת בטבלה בלי שימוש, לתאימות לאחור)
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS max_minutes_per_period FLOAT",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS limit_period VARCHAR(10)",
        # טעינה עצמית של תלמידים: חלק היתרה שהוא כסף התלמיד עצמו + מתג מוסד
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS self_funded FLOAT DEFAULT 0.0",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS allow_student_topup BOOLEAN DEFAULT TRUE",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS reset_requested_at TIMESTAMP",
        # מספרי טלפון נוספים על לקוח אחד: מצב משלוח נפרד לכל מספר
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS phones_separate BOOLEAN DEFAULT FALSE",
        # שלב ב' של הקראת כתבי-יד (routes/dictate.py) - תמחור לפי תווים, מחויב
        # ללקוח רק בפועל בעת שליחה סופית (ראה models.ManuscriptPage)
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS char_count INTEGER DEFAULT 0",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS cost FLOAT DEFAULT 0.0",
        # קריטי: הדיסק המקומי (manuscripts/) הוא אפמרי ב-Railway - מתאפס בכל
        # דיפלוי/הפעלה מחדש של הקונטיינר. בלי זה, קבצי כתבי-יד שהועלו לפני
        # דיפלוי אבדו בפועל בכל עדכון קוד. מעכשיו הקובץ נשמר גם ב-DB עצמו.
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS file_data BYTEA",
        # שלב ג' - "הגהה חוזרת": הלקוח מקבל את קובץ ה-Word במייל, מתקן בעצמו
        # בוורד האמיתי, ושולח את הקובץ המתוקן בחזרה במייל (routes/email_inbound.py,
        # נושא "הגהה {טלפון} {page_id}") - ראה models.ManuscriptPage.
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS proof_status VARCHAR(20)",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS proof_file_data BYTEA",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS proof_original_filename VARCHAR(255)",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS proof_requested_at TIMESTAMP",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS proof_completed_at TIMESTAMP",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS proof_cost FLOAT DEFAULT 0.0",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS proof_final_file_data BYTEA",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS proof_final_filename VARCHAR(255)",
        # השהיית הקראה + סימניה (routes/dictate.py - status='paused')
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS bookmark_page INTEGER",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS bookmark_note TEXT",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS paused_at TIMESTAMP",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS dictation_sessions INTEGER DEFAULT 0",
        # טבלאות אקסל מהקלטה (services/excel_tables.py)
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS excel_template_id INTEGER",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS excel_mode VARCHAR(10)",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS excel_file BYTEA",
        # מהירות הממשק: אינדקסים לשאילתות של הדשבורד והרשימות (מיון/סינון לפי תאריך וסטטוס)
        "CREATE INDEX IF NOT EXISTS ix_recordings_created_at ON recordings (created_at)",
        "CREATE INDEX IF NOT EXISTS ix_recordings_status ON recordings (status)",
        "CREATE INDEX IF NOT EXISTS ix_transactions_created_at ON transactions (created_at)",
        "CREATE INDEX IF NOT EXISTS ix_transactions_type_customer ON transactions (type, customer_id)",
        "CREATE INDEX IF NOT EXISTS ix_ocr_results_created_at ON ocr_results (created_at)",
        "CREATE INDEX IF NOT EXISTS ix_ocr_results_status ON ocr_results (status)",
        "CREATE INDEX IF NOT EXISTS ix_customers_created_at ON customers (created_at)",
        "CREATE INDEX IF NOT EXISTS ix_customer_messages_unread ON customer_messages (direction, is_read)",
        "CREATE INDEX IF NOT EXISTS ix_manuscript_pages_proof_status ON manuscript_pages (proof_status)",
        # עורך הגהה מובנה בדפדפן (עיצוב מלא/חיפוש-החלפה/בדיקת איות) - ראה
        # models.ManuscriptPage.proof_edited_content ו-routes/dictate.py.proof_save_edited
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS proof_edited_content JSONB",
        # סבבי הגהה נפרדים עם חיוב לפי דקות (ראה models.ProofingRound) -
        # מחליף את שדות ה-proof_* הבודדים שהיו ישירות על manuscript_pages
        # (תמיכה בכמה סבבי הגהה נפרדים על אותו כתב-יד, כל אחד עם שעון משלו).
        """CREATE TABLE IF NOT EXISTS proofing_rounds (
                id SERIAL PRIMARY KEY,
                manuscript_page_id INTEGER NOT NULL REFERENCES manuscript_pages(id),
                status VARCHAR(20) DEFAULT 'pending',
                customer_file_data BYTEA,
                customer_file_filename VARCHAR(255),
                requested_at TIMESTAMP DEFAULT NOW(),
                completed_at TIMESTAMP,
                timer_started_at TIMESTAMP,
                timer_accumulated_seconds FLOAT DEFAULT 0.0,
                edited_content JSONB,
                final_file_data BYTEA,
                final_filename VARCHAR(255),
                cost FLOAT DEFAULT 0.0,
                created_at TIMESTAMP DEFAULT NOW()
            )""",
        "CREATE INDEX IF NOT EXISTS ix_proofing_rounds_manuscript_page_id ON proofing_rounds (manuscript_page_id)",
        "CREATE INDEX IF NOT EXISTS ix_proofing_rounds_status ON proofing_rounds (status)",
        # מיגרציה חד-פעמית ואידמפוטנטית (ראה WHERE NOT EXISTS) - מעבירה כל
        # סבב הגהה "ישן" שהיה שמור ישירות על manuscript_pages (מהגרסה שלפני
        # ProofingRound) לשורה מתאימה בטבלה החדשה, כדי שלא ייעלם מידע היסטורי.
        # timer_accumulated_seconds נשאר 0 עבור נתונים ישנים אלה - הם חויבו
        # במחיר קבוע לסבב (הגרסה הקודמת), לא לפי זמן.
        """INSERT INTO proofing_rounds
                (manuscript_page_id, status, customer_file_data, customer_file_filename,
                 requested_at, completed_at, edited_content, final_file_data, final_filename, cost, created_at)
           SELECT id, proof_status, proof_file_data, proof_original_filename,
                  COALESCE(proof_requested_at, created_at), proof_completed_at, proof_edited_content,
                  proof_final_file_data, proof_final_filename, COALESCE(proof_cost, 0), COALESCE(proof_requested_at, created_at)
           FROM manuscript_pages
           WHERE proof_status IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM proofing_rounds WHERE manuscript_page_id = manuscript_pages.id)""",
        # מסך "פעילות מערכת" (/admin/maintenance) - מעקב עבודות רקע פעילות
        # (ראה models.ActiveJob, services/job_tracker.py) + מצב תחזוקה שדוחה
        # שיחות טלפון חדשות עד שמכבים אותו (ראה routes/api.py /api/transcribe)
        """CREATE TABLE IF NOT EXISTS active_jobs (
                id SERIAL PRIMARY KEY,
                kind VARCHAR(30) NOT NULL,
                label VARCHAR(255),
                started_at TIMESTAMP DEFAULT NOW()
            )""",
        "CREATE INDEX IF NOT EXISTS ix_active_jobs_kind ON active_jobs (kind)",
        "CREATE INDEX IF NOT EXISTS ix_active_jobs_started_at ON active_jobs (started_at)",
        # גיבוי קובץ אודיו שנקלט באימייל וממתין במצב תחזוקה (ראה
        # models.Recording.file_data, services/transcribe.resume_queued_recordings) -
        # אותה בעיית דיסק זמני כמו כתבי-היד, הפעם עבור הקלטות אימייל.
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS file_data BYTEA",
        # אותו דבר, הפעם עבור תמונות OCR שממתינות במצב תחזוקה (ראה
        # models.OcrResult.file_data, routes/email_inbound.resume_queued_ocr).
        "ALTER TABLE ocr_results ADD COLUMN IF NOT EXISTS file_data BYTEA",
        # פקס נכנס למערכת (הגהה/כתב יד חדש) - ראה models.Customer.fax_code,
        # models.IncomingFax, routes/email_inbound.py._handle_incoming_fax,
        # routes/dictate.py fax_inbox/fax_assign_*.
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS fax_code VARCHAR(10)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_customers_fax_code ON customers (fax_code) WHERE fax_code IS NOT NULL",
        """CREATE TABLE IF NOT EXISTS incoming_faxes (
                id SERIAL PRIMARY KEY,
                received_at TIMESTAMP DEFAULT NOW(),
                from_email VARCHAR(255),
                raw_subject VARCHAR(500),
                filename VARCHAR(255),
                file_data BYTEA,
                status VARCHAR(20) DEFAULT 'pending',
                assigned_customer_id INTEGER REFERENCES customers(id),
                assigned_manuscript_page_id INTEGER REFERENCES manuscript_pages(id),
                assigned_proofing_round_id INTEGER REFERENCES proofing_rounds(id),
                assigned_at TIMESTAMP,
                assigned_by VARCHAR(100),
                note VARCHAR(500)
            )""",
        "CREATE INDEX IF NOT EXISTS ix_incoming_faxes_received_at ON incoming_faxes (received_at)",
        "CREATE INDEX IF NOT EXISTS ix_incoming_faxes_status ON incoming_faxes (status)",
        "CREATE INDEX IF NOT EXISTS ix_incoming_faxes_assigned_customer_id ON incoming_faxes (assigned_customer_id)",
        # "לקוח-דמה" אחד לכל מוסד, להעלאת כתבי-יד כלליים שלא שייכים לתלמיד
        # ספציפי - ראה models.Customer.is_institution_self,
        # routes/institution.py.ensure_institution_self_customer.
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS is_institution_self BOOLEAN DEFAULT FALSE",
        # מסירת כתבי-יד/הגהות מוכנים בפקס ללקוחות ללא מייל (ראה
        # services/transcribe.py.send_pdf_fax, routes/dictate.py._send_manuscript_fax) -
        # אותם שדות מעקב בדיוק כמו recordings.fax_campaign_id/fax_status.
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS sent_via VARCHAR(10)",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS fax_campaign_id VARCHAR(64)",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS fax_status VARCHAR(32)",
        "ALTER TABLE manuscript_pages ADD COLUMN IF NOT EXISTS fax_status_note TEXT",
        "CREATE INDEX IF NOT EXISTS ix_manuscript_pages_fax_campaign_id ON manuscript_pages (fax_campaign_id)",
        "ALTER TABLE proofing_rounds ADD COLUMN IF NOT EXISTS sent_via VARCHAR(10)",
        "ALTER TABLE proofing_rounds ADD COLUMN IF NOT EXISTS sent_to VARCHAR(255)",
        "ALTER TABLE proofing_rounds ADD COLUMN IF NOT EXISTS fax_campaign_id VARCHAR(64)",
        "ALTER TABLE proofing_rounds ADD COLUMN IF NOT EXISTS fax_status VARCHAR(32)",
        "ALTER TABLE proofing_rounds ADD COLUMN IF NOT EXISTS fax_status_note TEXT",
        "ALTER TABLE customer_messages ADD COLUMN IF NOT EXISTS handled_note TEXT",
        "ALTER TABLE customer_messages ADD COLUMN IF NOT EXISTS handled_at TIMESTAMP",
        "ALTER TABLE general_inbox_messages ADD COLUMN IF NOT EXISTS handled_note TEXT",
        "ALTER TABLE general_inbox_messages ADD COLUMN IF NOT EXISTS handled_at TIMESTAMP",
        "ALTER TABLE voice_messages ADD COLUMN IF NOT EXISTS repeat_times INTEGER DEFAULT 1",
        "ALTER TABLE voice_message_heard ADD COLUMN IF NOT EXISTS times INTEGER DEFAULT 1",
        # הודעות קוליות: בכניסה רק הכרזה, ההודעה עצמה בשלוחה 9. מי שכבר שמע הודעה בכניסה (בשיטה
        # הקודמת) - נחשב שהאזין (רץ פעם אחת בלבד, כשהעמודה נוצרת)
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name='voice_message_heard' "
        "AND column_name='listened_at') THEN ALTER TABLE voice_message_heard ADD COLUMN listened_at TIMESTAMP; "
        "UPDATE voice_message_heard SET listened_at = COALESCE(heard_at, now()); END IF; END $$",
        "ALTER TABLE voice_message_heard ADD COLUMN IF NOT EXISTS announced INTEGER DEFAULT 0",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS admin_note TEXT",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS activated_reason VARCHAR(200)",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS want_summary BOOLEAN",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS transcript_speakers TEXT",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS speaker_roles TEXT",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS summary_at TIMESTAMP",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS summary_cost DOUBLE PRECISION",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS tzintuk_list VARCHAR(40)",
        # משימות: ערוץ יכול להיות שילוב (email,tzintuk / fax,tzintuk)
        "ALTER TABLE customer_tasks ALTER COLUMN channel TYPE VARCHAR(30)",
        # מיילים לאחרים: שרשור (מענה לתגובה)
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS alefbot_credits FLOAT",
        "ALTER TABLE email_replies ADD COLUMN IF NOT EXISTS message_id VARCHAR(300)",
        # משימות למנהל: קטגוריה (צבע) + צינתוק לטלפון המנהל
        "ALTER TABLE admin_tasks ADD COLUMN IF NOT EXISTS category VARCHAR(20) DEFAULT 'general'",
        "ALTER TABLE admin_tasks ADD COLUMN IF NOT EXISTS notified_at TIMESTAMP",
        # הגדרות ארוכות (יומן עדכוני גרסה) - בלי מגבלת 500 תווים
        "ALTER TABLE settings ALTER COLUMN value TYPE TEXT",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS status_at TIMESTAMP",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS billing_unit INTEGER",
        # אבטחת כניסת מוסדות: קוד כניסה נשמר כגיבוב (ארוך), נעילה אחרי ניסיונות שגויים, יומן כניסות
        "ALTER TABLE institutions ALTER COLUMN login_code TYPE VARCHAR(255)",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS failed_logins INTEGER DEFAULT 0",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS locked_until TIMESTAMP",
        "ALTER TABLE institutions ALTER COLUMN nedarim_token TYPE VARCHAR(500)",
        # תמלול של מוסד בלי יתרה מספיקה - ממתין לתשלום (כמו לקוח), נשלח במייל אחרי טעינה
        "ALTER TABLE institution_uploads ADD COLUMN IF NOT EXISTS send_to VARCHAR(200)",
        "ALTER TABLE institution_uploads ADD COLUMN IF NOT EXISTS charged BOOLEAN",
        # מבצע דקות תמלול חינם
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS promo_free BOOLEAN DEFAULT FALSE",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS promo_free_seconds INTEGER",
        # אזור המוסד: נגן עם טקסט, עריכת תמלול, מיתוג ה-Word
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS play_url TEXT",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS transcript_original TEXT",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS transcript_html TEXT",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS promo_declined BOOLEAN",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS transcribe_route VARCHAR(10)",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS transcribe_route VARCHAR(10)",
        "ALTER TABLE transcribe_compares ADD COLUMN IF NOT EXISTS options JSON",
        "ALTER TABLE transcribe_compares ADD COLUMN IF NOT EXISTS recording_id INTEGER",
        "ALTER TABLE transcribe_compares ADD COLUMN IF NOT EXISTS play_path TEXT",
        "ALTER TABLE transcribe_compares ADD COLUMN IF NOT EXISTS alef_text TEXT",
        "ALTER TABLE transcribe_compares ADD COLUMN IF NOT EXISTS analysis JSON",
        "ALTER TABLE transcribe_compares ADD COLUMN IF NOT EXISTS analysis_status VARCHAR(20)",
        "ALTER TABLE transcribe_compares ADD COLUMN IF NOT EXISTS alef_status VARCHAR(20)",
        "ALTER TABLE customer_messages ADD COLUMN IF NOT EXISTS subject VARCHAR(500)",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS ad_campaign_id INTEGER",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS ad_manual BOOLEAN DEFAULT FALSE",
        "ALTER TABLE transcribe_compares ADD COLUMN IF NOT EXISTS g_text TEXT",
        "ALTER TABLE email_addresses ADD COLUMN IF NOT EXISTS manual BOOLEAN DEFAULT FALSE",
        "ALTER TABLE email_addresses ADD COLUMN IF NOT EXISTS name VARCHAR(200)",
        "ALTER TABLE email_addresses ADD COLUMN IF NOT EXISTS phone VARCHAR(40)",
        "ALTER TABLE email_addresses ADD COLUMN IF NOT EXISTS note VARCHAR(300)",
        "ALTER TABLE email_addresses ADD COLUMN IF NOT EXISTS owner_type VARCHAR(60)",
        "ALTER TABLE email_addresses ADD COLUMN IF NOT EXISTS owner_name VARCHAR(200)",
        "ALTER TABLE email_addresses ADD COLUMN IF NOT EXISTS owner_phone VARCHAR(40)",
        "ALTER TABLE email_addresses ADD COLUMN IF NOT EXISTS owner_customer_id INTEGER",
        "ALTER TABLE email_addresses ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMP",
        "ALTER TABLE email_addresses ADD COLUMN IF NOT EXISTS removed_at TIMESTAMP",
        "ALTER TABLE transcribe_compares ADD COLUMN IF NOT EXISTS g_seconds FLOAT",
        "CREATE INDEX IF NOT EXISTS ix_customers_ad_campaign_id ON customers (ad_campaign_id)",
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS transcribe_terms TEXT",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS transcribe_terms TEXT",
        "ALTER TABLE institution_uploads ADD COLUMN IF NOT EXISTS transcript_html TEXT",
        "ALTER TABLE customer_charge_logs ADD COLUMN IF NOT EXISTS kind VARCHAR(10) DEFAULT 'iframe'",
        "ALTER TABLE customer_charge_logs ADD COLUMN IF NOT EXISTS history_id VARCHAR(64)",
        "ALTER TABLE customer_charge_logs ADD COLUMN IF NOT EXISTS receipt_url VARCHAR(500)",
        "ALTER TABLE recordings ADD COLUMN IF NOT EXISTS edited_at TIMESTAMP",
        "ALTER TABLE institution_uploads ADD COLUMN IF NOT EXISTS play_url TEXT",
        "ALTER TABLE institution_uploads ADD COLUMN IF NOT EXISTS transcript_original TEXT",
        "ALTER TABLE institution_uploads ADD COLUMN IF NOT EXISTS edited_at TIMESTAMP",
        "ALTER TABLE institution_uploads ADD COLUMN IF NOT EXISTS source VARCHAR(10)",
        "ALTER TABLE institution_uploads ADD COLUMN IF NOT EXISTS status_at TIMESTAMP",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS logo_data BYTEA",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS logo_mime VARCHAR(40)",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS brand_title VARCHAR(200)",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS brand_subtitle VARCHAR(200)",
        "CREATE INDEX IF NOT EXISTS ix_institution_uploads_inst_created ON institution_uploads (institution_id, created_at DESC)",
        # אינדקסים למהירות (create_all לא מוסיף אינדקסים לטבלאות קיימות - לכן במפורש; IF NOT EXISTS = בטוח)
        "CREATE INDEX IF NOT EXISTS ix_transactions_recording_id ON transactions (recording_id)",
        "CREATE INDEX IF NOT EXISTS ix_recordings_customer_created ON recordings (customer_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS ix_recordings_created_at ON recordings (created_at)",
        "CREATE INDEX IF NOT EXISTS ix_recordings_status ON recordings (status)",
        "CREATE INDEX IF NOT EXISTS ix_transactions_customer_created ON transactions (customer_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS ix_transactions_created_at ON transactions (created_at)",
        "CREATE INDEX IF NOT EXISTS ix_manager_messages_status_created ON manager_messages (status, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS ix_manager_messages_created_at ON manager_messages (created_at DESC)",
        "CREATE INDEX IF NOT EXISTS ix_customer_messages_unread ON customer_messages (direction, is_read)",
        "CREATE INDEX IF NOT EXISTS ix_general_inbox_read_updated ON general_inbox_messages (is_read, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS ix_email_replies_customer_heard ON email_replies (customer_id, heard_at)",
        "CREATE INDEX IF NOT EXISTS ix_inst_chat_inst_dir_read ON institution_chat_messages (institution_id, direction, is_read)",
        # ניהול תלמידים: קבוצות, זיכוי חודשי אוטומטי, התראת יתרה נמוכה
        "ALTER TABLE customers ADD COLUMN IF NOT EXISTS student_group_id INTEGER REFERENCES student_groups(id) ON DELETE SET NULL",
        "CREATE INDEX IF NOT EXISTS ix_customers_student_group_id ON customers (student_group_id)",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS monthly_credit_amount FLOAT",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS monthly_credit_group_id INTEGER",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS monthly_credit_last VARCHAR(7)",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS low_balance_threshold FLOAT",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS low_balance_email BOOLEAN DEFAULT FALSE",
        "ALTER TABLE institutions ADD COLUMN IF NOT EXISTS low_balance_last_sent TIMESTAMP",
        # תיקון חד-פעמי: הקלטות שחיכו לתשלום ונשלחו אחרי טעינה, אבל נשארו "שולחת ללקוח" (באג שתוקן) -
        # רק כאלה שחויבו בפועל וקיבלו התראת "תקועה". ההתראות עצמן נסגרות לבד ב-stuck_watch.
        "UPDATE recordings r SET status = 'delivered' WHERE r.status = 'transcribed' AND r.cost > 0 "
        "AND r.created_at < now() - interval '1 hour' "
        "AND EXISTS (SELECT 1 FROM transactions t WHERE t.recording_id = r.id AND t.type = 'debit') "
        "AND EXISTS (SELECT 1 FROM manager_messages m WHERE m.call_id = r.call_id AND m.source = 'recording_error' "
        "AND m.transcript LIKE '%תקועה%')",
        "ALTER TABLE outgoing_emails ADD COLUMN IF NOT EXISTS thread_ref VARCHAR(12)",
        "ALTER TABLE outgoing_emails ADD COLUMN IF NOT EXISTS in_reply_to_id INTEGER",
        "CREATE INDEX IF NOT EXISTS ix_outgoing_emails_thread_ref ON outgoing_emails (thread_ref)",
        "UPDATE outgoing_emails SET thread_ref = ref WHERE thread_ref IS NULL",
        "CREATE INDEX IF NOT EXISTS ix_proofing_rounds_fax_campaign_id ON proofing_rounds (fax_campaign_id)",
        # שינוי מינוח: "מסמכים כלליים" -> "קלדנות דיגיטלית" (הלקוחות לא
        # אמורים לדעת שמדובר בהקראה בטלפון) - מתקן גם את לקוחות-הדמה
        # שכבר נוצרו לפני השינוי (idempotent: בפעם השנייה שום שורה לא תואמת).
        "UPDATE customers SET student_display_name = REPLACE(student_display_name, 'מסמכים כלליים - ', 'קלדנות דיגיטלית - ') WHERE is_institution_self = TRUE AND student_display_name LIKE 'מסמכים כלליים - %'",
    ]
    logger = logging.getLogger(__name__)
    ok, failed = 0, 0
    # כל שורה בעסקה (transaction) ונפרדת משלה - כדי שכישלון בשורה אחת (למשל
    # עמודה שכבר קיימת בפורמט אחר, או טבלה שעדיין לא נוצרה) לא יעצור את כל
    # שאר המיגרציות שאחריה. זו הייתה תקלה אמיתית שקרתה בעבר: כל המיגרציה
    # הייתה בלוק try אחד עם commit יחיד, ושורה ראשונה שנכשלה חסמה את כל השאר.
    statements.append("ALTER TABLE customers ADD COLUMN IF NOT EXISTS activated_at TIMESTAMP")
    statements.append("CREATE INDEX IF NOT EXISTS ix_customers_activated_at ON customers (activated_at)")
    from services.customer_activity import statements as _activity_statements
    statements.extend(_activity_statements())          # לקוח פעיל מול מתקשר - סימון מי שכבר עשה פעולה
    for stmt in statements:
        try:
            with db.engine.connect() as conn:
                conn.execute(db.text(stmt))
                conn.commit()
            ok += 1
        except Exception as e:
            failed += 1
            logger.warning(f"Migration statement skipped ({stmt[:60]}...): {e}")
    logger.info(f"Migration: {ok} statements applied, {failed} skipped")
    _hash_plain_institution_codes(logger)


def _hash_plain_institution_codes(logger):
    """חד-פעמי (ובטוח להרצה חוזרת): קודי כניסה של מוסדות שנשמרו פעם כטקסט גלוי -
    מוחלפים בגיבוב שלהם. הקוד עצמו ממשיך לעבוד, רק שכבר לא ניתן לקרוא אותו מבסיס הנתונים."""
    try:
        from werkzeug.security import generate_password_hash
        from models import Institution
        n = 0
        for inst in Institution.query.filter(Institution.login_code.isnot(None)).all():
            code = inst.login_code or ''
            if code and not (':' in code and '$' in code):
                inst.login_code = generate_password_hash(code)
                n += 1
        if n:
            db.session.commit()
            logger.info(f'Migration: {n} institution login codes hashed')
    except Exception as e:
        db.session.rollback()
        logger.warning(f'Migration: hashing institution login codes skipped: {e}')


def _create_default_admin():
    # כבר לא יוצרים מנהל ברירת מחדל (admin/admin123): הכניסה של המנהל נקבעת רק במשתני
    # הסביבה ADMIN_USERNAME / ADMIN_PASSWORD (ראה routes/admin.py login).
    return

app = create_app()
if __name__ == '__main__':
    app.run(debug=False, host='0.0.0.0', port=5000)
