from app import db
from flask_login import UserMixin
from datetime import datetime

class Customer(db.Model):
    __tablename__ = 'customers'
    id = db.Column(db.Integer, primary_key=True)
    phone = db.Column(db.String(20), unique=True, nullable=True, index=True)
    name = db.Column(db.String(100))
    email = db.Column(db.String(200))
    fax = db.Column(db.String(20))
    # קוד אישי (5 ספרות, ייחודי) שהלקוח כותב יחד עם הטלפון שלו בעמוד הראשון
    # כשהוא שולח פקס נכנס למערכת - עוזר לנציג לזהות בוודאות למי הפקס שייך
    # (בנוסף לטלפון שכתוב), במיוחד אם הכתב יד לא ברור. נוצר עצלנית (lazy) -
    # ראה routes/dictate.py._ensure_customer_fax_code - ולא בהכרח קיים לכל
    # לקוח ישן. ראה גם models.IncomingFax לשיוך פקסים נכנסים שהתקבלו.
    fax_code = db.Column(db.String(10), unique=True, nullable=True, index=True)
    # active_history: שנדע את הערך הקודם בכל שינוי יתרה (ראה _track_self_funded למטה)
    balance = db.column_property(db.Column(db.Float, default=0.0), active_history=True)
    # החלק מהיתרה של תלמיד מוסד שהוא כסף של התלמיד עצמו (טעינה עצמית, או יתרה
    # שהייתה לו כלקוח עצמאי לפני שצורף למוסד) - ולכן המוסד לא יכול להוריד אותו.
    # שאר היתרה (balance - self_funded) היא כסף שהמוסד נתן. הצריכה יורדת קודם
    # מחלק המוסד. ראה routes/institution_students.py credit_student.
    self_funded = db.Column(db.Float, default=0.0)
    is_blocked = db.Column(db.Boolean, default=False)
    delivery_method = db.Column(db.String(10), default='email')
    default_settings = db.Column(db.JSON, nullable=True)  # ברירות מחדל: tier, language, output_language
    billing_unit = db.Column(db.Integer, nullable=True)   # יחידת חיוב בדקות: 5 או 20 (ריק = 20, המחירון הרגיל)
    transcription_tier = db.Column(db.String(10), default='basic')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # עשה פעולה כלשהי (services/customer_activity.py). ריק = רק התקשר - מוצג ב"מתקשרים" ולא ב"לקוחות"
    activated_at = db.Column(db.DateTime, nullable=True, index=True)
    activated_reason = db.Column(db.String(200))   # למה הוא "לקוח" ולא רק מתקשר (services/customer_activity)
    admin_note = db.Column(db.Text)       # הערה פנימית בכרטיס הלקוח (רק המנהל רואה)
    recordings = db.relationship('Recording', backref='customer', lazy=True)
    transactions = db.relationship('Transaction', backref='customer', lazy=True)
    # מספרי טלפון נוספים שמשויכים לאותו לקוח/חשבון חיוב (למשל בעל ואשה): יתרה אחת,
    # היסטוריה אחת. ראה CustomerPhone ו-services/customer_phones.py.
    extra_phones = db.relationship('CustomerPhone', backref='customer', lazy=True,
                                   cascade='all, delete-orphan', order_by='CustomerPhone.id')
    # כבוי (ברירת מחדל): כל התמלולים נשלחים למייל/פקס של הלקוח. דלוק: לכל מספר
    # אפשר להגדיר מייל/פקס משלו (מספר בלי הגדרה - נופל חזרה לשל הלקוח).
    phones_separate = db.Column(db.Boolean, nullable=True, default=False)
    # רשימת הצינתוקים האישית של הלקוח בימות (נוצרת כשהוא מקיש 4 בשלוחה 9) - services/voice_messages
    tzintuk_list = db.Column(db.String(40), nullable=True)
    # מסלול התמלול במנוע v3: None = זיהוי אוטומטי, 'torah' / 'simple' = קבוע ללקוח (services/transcribe_v3.py)
    transcribe_route = db.Column(db.String(10), nullable=True)
    transcribe_terms = db.Column(db.Text, nullable=True)      # שמות ומונחים שהלקוח/המוסד הגדירו לתמלול

    # --- שיוך למוסד (תלמיד) ---
    # לקוח "רגיל" (הרשמה עצמאית) - institution_id ריק. "תלמיד" ששייך למוסד -
    # אותה טבלה בדיוק, כדי לעשות שימוש חוזר מלא בצנרת ההקלטה/תמלול/חיוב
    # הקיימת, רק עם institution_id ומספר תלמיד (student_number) ממולאים.
    institution_id = db.Column(db.Integer, db.ForeignKey('institutions.id'), nullable=True, index=True)
    student_number = db.Column(db.String(10), unique=True, nullable=True, index=True)  # 6 ספרות, לזיהוי בשלוחה 7
    student_display_name = db.Column(db.String(100), nullable=True)  # שם שהמוסד נתן לתלמיד (עשוי להיות שונה מ-name)
    promo_free = db.Column(db.Boolean, nullable=True, default=False)   # מסומן למבצע דקות החינם (כשהמבצע "ללקוחות מסומנים")
    student_group_id = db.Column(db.Integer, db.ForeignKey('student_groups.id', ondelete='SET NULL'), nullable=True, index=True)  # קבוצה/שיעור במוסד
    # "לקוח-דמה" אחד לכל מוסד (נוצר עצלנית - ראה routes/institution.py
    # ensure_institution_self_customer) המייצג את המוסד עצמו ולא תלמיד
    # ספציפי - משמש להעלאת כתבי-יד כלליים של המוסד (לא קשורים לתלמיד בודד),
    # דרך אותם מסכים/routes בדיוק של תלמיד רגיל (student_detail וכו').
    is_institution_self = db.Column(db.Boolean, nullable=True, default=False)
    # ניתוח פרסומות: שיוך ידני של הלקוח לפרסום (ad_manual=True). בלי שיוך ידני - משוער לפי תאריך ההצטרפות.
    # ad_manual=True ו-ad_campaign_id ריק = "ללא פרסום" (ידני)
    ad_campaign_id = db.Column(db.Integer, nullable=True, index=True)
    ad_manual = db.Column(db.Boolean, nullable=True, default=False)

    # כניסה לאזור הלקוח (routes/customer_portal.py) דרך Flask-Login - בלי UserMixin, שמשנה את
    # השוואת האובייקטים (==) לפי מזהה ועלול לשבור קוד קיים שמשווה לקוחות
    is_authenticated = True
    is_anonymous = False

    @property
    def is_active(self):
        return not self.is_blocked

    def get_id(self):
        # קידומת ייחודית - כמו 'inst-' של מוסדות
        return f'cust-{self.id}'

    @property
    def display_name(self):
        """שם תצוגה בטוח לתבניות של הצוות (fallback מסודר) - לעולם לא
        None/מחרוזת ריקה. תלמידי מוסד לרוב לא ממלאים טלפון (אופציונלי -
        ראה routes/institution_students.py add_student), ולפני שדה זה נוצר
        תבניות שהציגו רק customer.phone הציגו את המחרוזת "None" ממש
        (Jinja מדפיס str(None) כשאין finalize) - זה היה הבאג שדווח בפועל."""
        return self.student_display_name or self.name or self.phone or '—'


class Institution(db.Model, UserMixin):
    """מוסד משלם - מקבל ממשק ניהול לתלמידים משלו. ההתחברות נפרדת לגמרי
    מ-AdminUser (מנהל-העל של כל המערכת); ראה routes/institution.py."""
    __tablename__ = 'institutions'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    transcribe_route = db.Column(db.String(10), nullable=True)
    transcribe_terms = db.Column(db.Text, nullable=True)      # שמות ומונחים שהלקוח/המוסד הגדירו לתמלול   # v3: None אוטומטי / torah / simple - חל על כל התלמידים
    email = db.Column(db.String(200), nullable=True)   # התחברות אפשרית לפי מייל
    phone = db.Column(db.String(20), nullable=True)    # התחברות אפשרית לפי טלפון
    login_code = db.Column(db.String(255), nullable=True)     # גיבוב (scrypt) של הקוד הזמני - הקוד עצמו לא נשמר
    password_hash = db.Column(db.String(256), nullable=True)  # מוגדר בכניסה ראשונה, מחליף את login_code
    reset_requested_at = db.Column(db.DateTime, nullable=True)  # "שכחתי סיסמה": הקוד שנשלח תקף 30 דקות, בלי למחוק את הסיסמה הקיימת
    google_id = db.Column(db.String(100), nullable=True, unique=True)  # אימות גוגל אופציונלי, ללא קוד
    balance = db.Column(db.Float, default=0.0)   # יתרה כללית של המוסד (מוזן ע"י מנהל-העל / חיוב אשראי)
    is_blocked = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # --- הגדרות מוסד ---
    max_usage_per_student = db.Column(db.Float, nullable=True)  # ישן, לא בשימוש יותר - הוחלף ע"י max_minutes_per_period+limit_period
    max_minutes_per_period = db.Column(db.Float, nullable=True)  # מגבלת דקות תמלול לתלמיד בתקופה (יומית/שבועית), ריק = ללא הגבלה
    limit_period = db.Column(db.String(10), nullable=True)  # 'day' או 'week'
    allowed_hours_start = db.Column(db.String(5), nullable=True)  # "HH:MM", ריק = ללא הגבלת שעות
    allowed_hours_end = db.Column(db.String(5), nullable=True)
    notify_email = db.Column(db.String(200), nullable=True)  # מייל שאליו מגיעים כל התמלולים עם פרטי התלמיד
    notify_fax = db.Column(db.String(20), nullable=True)
    authorized_logins = db.Column(db.JSON, nullable=True)  # [{"email":..., "name":...}, ...] - מורשי כניסה נוספים
    # האם תלמידי המוסד רשאים לטעון יתרה בעצמם (בנוסף למה שהמוסד נותן להם). פועל רק
    # כשהמתג המרכזי בהגדרות הניהול (allow_student_self_topup) דלוק. ברירת מחדל: מותר.
    allow_student_topup = db.Column(db.Boolean, nullable=True, default=True)

    # --- הגדרות חיוב (נדרים פלוס - ראו routes/institution_billing.py) ---
    card_last4 = db.Column(db.String(4), nullable=True)
    nedarim_token = db.Column(db.String(500), nullable=True)  # טוקן חיוב קבוע - נשמר מוצפן (AES-256-GCM), גישה רק דרך secret_token
    billing_unit = db.Column(db.Integer, nullable=True)   # 5 = חיוב לפי 5 דקות (המוסד וברירת מחדל לתלמידים); ריק/20 = לפי 20
    failed_logins = db.Column(db.Integer, nullable=True, default=0)   # ניסיונות שגויים רצופים
    locked_until = db.Column(db.DateTime, nullable=True)              # נעילה זמנית אחרי 10 ניסיונות שגויים
    # זיכוי חודשי אוטומטי לתלמידים (מיתרת המוסד), בתחילת כל חודש
    monthly_credit_amount = db.Column(db.Float, nullable=True)
    monthly_credit_group_id = db.Column(db.Integer, nullable=True)    # ריק = כל התלמידים הפעילים
    monthly_credit_last = db.Column(db.String(7), nullable=True)      # 'YYYY-MM' של הזיכוי האחרון שבוצע
    # התראת יתרה נמוכה: סימון ברשימה + מייל שבועי למוסד
    low_balance_threshold = db.Column(db.Float, nullable=True)        # ריק = 5 ₪
    low_balance_email = db.Column(db.Boolean, nullable=True, default=False)
    # מיתוג: לוגו ושם לכותרת קובצי ה-Word (הלוגו נטען רק כשצריך - deferred)
    logo_data = db.deferred(db.Column(db.LargeBinary, nullable=True))
    logo_mime = db.Column(db.String(40), nullable=True)
    brand_title = db.Column(db.String(200), nullable=True)   # שם לכותרת ה-Word (ריק = שם המוסד)
    brand_subtitle = db.Column(db.String(200), nullable=True)  # שורה שנייה (כתובת/טלפון) - אופציונלי
    low_balance_last_sent = db.Column(db.DateTime, nullable=True)

    @property
    def secret_token(self):
        from services.crypto import decrypt
        return decrypt(self.nedarim_token)

    @secret_token.setter
    def secret_token(self, value):
        from services.crypto import encrypt
        self.nedarim_token = encrypt(value) if value else None

    students = db.relationship('Customer', backref='institution', lazy=True,
                                foreign_keys='Customer.institution_id')

    def get_id(self):
        # קידומת ייחודית - כדי שה-user_loader המשותף (routes/admin.py) יידע
        # להבדיל בין התחברות מוסד להתחברות מנהל-על, ששתיהן משתמשות באותו
        # Flask-Login LoginManager יחיד.
        return f'inst-{self.id}'


class InstitutionChargeLog(db.Model):
    """יומן חיובי אשראי בפועל של המוסד (נדרים פלוס), נפרד מ-Transaction
    שמתעד תנועות ביתרת תלמיד בודד."""
    __tablename__ = 'institution_charge_logs'
    id = db.Column(db.Integer, primary_key=True)
    institution_id = db.Column(db.Integer, db.ForeignKey('institutions.id'), nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False)
    status = db.Column(db.String(20), default='pending')  # pending / success / failed
    provider_ref = db.Column(db.String(200), nullable=True)  # מזהה עסקה אצל נדרים פלוס
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    institution = db.relationship('Institution', backref='charge_logs')


class InstitutionUpload(db.Model):
    """תמלול אד-הוק שמנהל המוסד מעלה בעצמו דרך לשונית 'יצירת תמלול' (לא
    קשור לתלמיד ספציפי, ולא צורך את יתרת תלמיד - זה כלי עבודה של המוסד
    עצמו). מעובד ברקע (thread) כדי לא לחסום את הדפדפן; הלשונית מבצעת
    polling לפי status ומציגה גלגל שיניים עד ל-done."""
    __tablename__ = 'institution_uploads'
    id = db.Column(db.Integer, primary_key=True)
    institution_id = db.Column(db.Integer, db.ForeignKey('institutions.id'), nullable=False, index=True)
    original_filename = db.Column(db.String(255))
    tier = db.Column(db.String(20), default='gemini')
    status = db.Column(db.String(20), default='processing')  # processing / done / error
    transcript = db.Column(db.Text)
    docx_filename = db.Column(db.String(255))  # שם קובץ ה-Word המוכן בתוך static/fax_tmp
    error_message = db.Column(db.Text)
    duration_seconds = db.Column(db.Integer, nullable=True)
    cost = db.Column(db.Float, nullable=True)  # מנוכה מיתרת המוסד (Institution.balance)
    send_to = db.Column(db.String(200), nullable=True)   # מייל לשליחת התמלול (אם סומן) - גם אחרי שחרור מהמתנה לתשלום
    charged = db.Column(db.Boolean, nullable=True)       # True = העלות כבר ירדה מיתרת המוסד
    play_url = db.Column(db.Text, nullable=True)          # השמע בימות (DownloadFile) - לנגן באזור המוסד
    transcript_original = db.Column(db.Text, nullable=True)  # התמלול לפני עריכה ידנית (לשחזור)
    edited_at = db.Column(db.DateTime, nullable=True)
    transcript_html = db.Column(db.Text, nullable=True)      # גרסה מעוצבת מעורך ה-Word באתר
    source = db.Column(db.String(10), nullable=True)      # file / record / link
    status_at = db.Column(db.DateTime, nullable=True)     # מתי הסטטוס השתנה (לפיד "עכשיו במוסד" ולהתראות)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    institution = db.relationship('Institution', backref='uploads')


class StudentGroup(db.Model):
    """קבוצה/שיעור בתוך מוסד - לסינון תלמידים, זיכוי לקבוצה ודוח עלויות לפי קבוצה."""
    __tablename__ = 'student_groups'
    id = db.Column(db.Integer, primary_key=True)
    institution_id = db.Column(db.Integer, db.ForeignKey('institutions.id', ondelete='CASCADE'), nullable=False, index=True)
    name = db.Column(db.String(80), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class InstitutionChatMessage(db.Model):
    """התכתבות בין מוסד להנהלת המערכת (לשונית "צור קשר" באזור המוסד ו"מוסדות" בהודעות למנהל).
    in = מהמוסד (מהאתר או בתשובה למייל), out = מהמנהל (נשלח גם במייל למוסד)."""
    __tablename__ = 'institution_chat_messages'
    id = db.Column(db.Integer, primary_key=True)
    institution_id = db.Column(db.Integer, db.ForeignKey('institutions.id', ondelete='CASCADE'), nullable=False, index=True)
    direction = db.Column(db.String(4), nullable=False)          # 'in' / 'out'
    body = db.Column(db.Text, nullable=False)
    via = db.Column(db.String(10), default='web')                # web / email
    sender = db.Column(db.String(200))                           # מי שלח (מייל המוסד / מורשה כניסה)
    is_read = db.Column(db.Boolean, default=False)                # נקרא ע"י הצד השני
    message_id = db.Column(db.String(255), index=True)           # Message-ID של המייל היוצא (לשרשור תגובות)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class InstitutionLoginLog(db.Model):
    """יומן כניסות לאזור המוסד - זמן, שיטה (סיסמה/קוד/גוגל), הצלחה, IP. בלי סיסמאות או קודים."""
    __tablename__ = 'institution_login_logs'
    id = db.Column(db.Integer, primary_key=True)
    institution_id = db.Column(db.Integer, db.ForeignKey('institutions.id', ondelete='CASCADE'), nullable=False, index=True)
    method = db.Column(db.String(20))
    success = db.Column(db.Boolean, default=False)
    ip = db.Column(db.String(64))
    user_agent = db.Column(db.String(200))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

class Recording(db.Model):
    __tablename__ = 'recordings'
    id = db.Column(db.Integer, primary_key=True)
    promo_free_seconds = db.Column(db.Integer, nullable=True)   # כמה מהאורך היה חינם במבצע דקות החינם
    promo_declined = db.Column(db.Boolean, nullable=True)       # הלקוח בחר בשיחה לא לממש את ההקלטה החינמית (להמשיך בתשלום)
    play_url = db.Column(db.Text, nullable=True)             # השמע בימות לנגן באזור המוסד (כשהמקור לא מימות)
    transcript_original = db.Column(db.Text, nullable=True)  # התמלול לפני עריכה ידנית באזור המוסד (לשחזור)
    edited_at = db.Column(db.DateTime, nullable=True)
    transcript_html = db.Column(db.Text, nullable=True)      # גרסה מעוצבת מעורך ה-Word באתר (transcript נשאר הטקסט)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    call_id = db.Column(db.String(100), unique=True)
    duration_seconds = db.Column(db.Integer, default=0)
    cost = db.Column(db.Float, default=0.0)
    transcript = db.Column(db.Text)
    summary = db.Column(db.Text)
    transcript_speakers = db.deferred(db.Column(db.Text))   # התמלול עם סימוני דוברים [ד1] - רק לסיכום AI, לא ללקוח
    speaker_roles = db.Column(db.Text)                   # JSON: מספר דובר -> תפקיד ("1": "המטפל") - מהסיכום
    want_summary = db.Column(db.Boolean)                 # ביקשו סיכום AI (ברירת מחדל / תפריט / מייל) - services/ai_summary
    summary_at = db.Column(db.DateTime)                  # מתי נוצר הסיכום
    summary_cost = db.Column(db.Float)                   # כמה חויב על הסיכום
    status = db.Column(db.String(30), default='recording')
    progress = db.Column(db.Integer)   # אחוז התקדמות התמלול (0-100), ללוח החי בממשק
    delivery_method = db.Column(db.String(10))
    delivered_to = db.Column(db.String(200))
    alefbot_job_id = db.Column(db.String(100))
    alefbot_credits = db.Column(db.Float, nullable=True)   # קרדיטים שאלף בוט חייב על התמלול (credits_used)
    rec_url = db.Column(db.String(500))
    source_filename = db.Column(db.String(255), nullable=True)
    fax_campaign_id = db.Column(db.String(64), nullable=True, index=True)
    fax_status = db.Column(db.String(32), nullable=True)
    fax_status_note = db.Column(db.Text, nullable=True)
    # הקלטות ממתינות לתשלום
    transcription_tier = db.Column(db.String(10), nullable=True)
    language = db.Column(db.String(10), nullable=True)
    output_language = db.Column(db.String(10), nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)  # תפוגה אחרי 72 שעות
    # גיבוי בייטים של קובץ אודיו שהתקבל באימייל, לתקופה שבה הוא ממתין
    # ב"מצב תחזוקה" (status='queued_maintenance'). rec_url של הקלטת אימייל
    # מצביע על קובץ בדיסק המקומי של השרת - שנמחק בכל דפלוי/הפעלה מחדש
    # ב-Railway (בניגוד לשיחות טלפון, שה-rec_url שלהן מצביע לשרת חיצוני
    # של ימות המשיח). בלי הגיבוי הזה, הקלטת אימייל שממתינה במצב תחזוקה
    # תאבד את הקובץ בדיוק כמו הבאג שתיקנו בעבר בכתבי היד. נשמר רק כשבאמת
    # נכנסים לתור (לא לכל הקלטה) כדי לא לנפח את הטבלה סתם.
    file_data = db.Column(db.LargeBinary, nullable=True)
    # טבלת אקסל מהקלטה (transcription_tier='excel', ראה services/excel_tables.py)
    excel_template_id = db.Column(db.Integer, nullable=True)
    excel_mode = db.Column(db.String(10), nullable=True)      # 'new' / 'continue'
    excel_file = db.Column(db.LargeBinary, nullable=True)     # הקובץ שנשלח - לשליחה חוזרת בשלוחה 8
    status_at = db.Column(db.DateTime, nullable=True)   # מתי הסטטוס השתנה לאחרונה (לזיהוי "תקועה")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ExcelTemplate(db.Model):
    """תבנית טבלה של לקוח (שלוחה 1 ← 3 בטלפון): שם מוקלט בקול הלקוח + רשימת עמודות.
    rows - השורות שהצטברו עד עכשיו (להמשך הטבלה בהקלטה הבאה), JSON: [{עמודה: ערך}]."""
    __tablename__ = 'excel_templates'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=True)           # תמלול של השם (לממשק ולשם הקובץ)
    name_audio = db.Column(db.String(300), nullable=True)     # נתיב ההקלטה בימות (בלי סיומת) - מושמע בתפריט
    columns_json = db.Column(db.Text, nullable=False, default='[]')
    rows_json = db.Column(db.Text, nullable=False, default='[]')
    rows_updated_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)


class Transaction(db.Model):
    __tablename__ = 'transactions'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False)
    type = db.Column(db.String(20))
    description = db.Column(db.String(200))
    recording_id = db.Column(db.Integer, db.ForeignKey('recordings.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Settings(db.Model):
    __tablename__ = 'settings'
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.Text)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class AdminUser(db.Model, UserMixin):
    __tablename__ = 'admin_users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), unique=True, nullable=False)
    password_hash = db.Column(db.String(256))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class CallSession(db.Model):
    __tablename__ = 'call_sessions'
    id = db.Column(db.Integer, primary_key=True)
    call_id = db.Column(db.String(100), unique=True, nullable=False, index=True)
    step = db.Column(db.String(50), default='')
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class DevRequest(db.Model):
    """בקשת פיתוח (ממשק הניהול ← "בקשות פיתוח"): רעיונות ובקשות של לקוחות לפיתוח עתידי."""
    __tablename__ = 'dev_requests'
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(300), nullable=False)
    details = db.Column(db.Text, nullable=True)
    requested_by = db.Column(db.String(200), nullable=True)    # שם/טלפון של מי שביקש
    priority = db.Column(db.String(10), default='normal')      # low / normal / high
    status = db.Column(db.String(20), default='new', index=True)  # new / planned / in_progress / done / rejected
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)
    done_at = db.Column(db.DateTime, nullable=True)


class FeatureNote(db.Model):
    """הסבר מוכן על פיתוח קיים - להעתקה ושליחה ללקוחות (ממשק הניהול ← "בקשות פיתוח")."""
    __tablename__ = 'feature_notes'
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False, default='')
    position = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)


class EmailTemplate(db.Model):
    """נוסח ערוך של סוג מייל ללקוחות (services/email_templates.py). אין שורה = נשלח נוסח ברירת המחדל."""
    __tablename__ = 'email_templates'
    key = db.Column(db.String(64), primary_key=True)
    subject = db.Column(db.Text, default='')
    body = db.Column(db.Text, default='')
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)


class MarketingDay(db.Model):
    """עיגול השיווק היומי (ממשק הניהול): מה עשיתי היום לשיווק, רעיונות איך להביא עוד אנשים,
    וכמה זמן הקדשתי לזה (היעד: 10 דקות ביום). שורה אחת לכל יום (לפי שעון ישראל)."""
    __tablename__ = 'marketing_days'
    id = db.Column(db.Integer, primary_key=True)
    day = db.Column(db.Date, unique=True, nullable=False, index=True)
    done_text = db.Column(db.Text, default='')
    ideas_text = db.Column(db.Text, default='')
    seconds = db.Column(db.Integer, default=0)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)


class MarketingTask(db.Model):
    """משימה לשיווק ("מה צריך לעשות בשביל זה") - נשארת פתוחה מיום ליום עד שמסמנים שבוצעה."""
    __tablename__ = 'marketing_tasks'
    id = db.Column(db.Integer, primary_key=True)
    text = db.Column(db.Text, nullable=False)
    done = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    done_at = db.Column(db.DateTime)


class ManagerMessage(db.Model):
    __tablename__ = 'manager_messages'
    id = db.Column(db.Integer, primary_key=True)
    phone = db.Column(db.String(20), nullable=False)
    name = db.Column(db.String(100))
    email = db.Column(db.String(200))
    fax = db.Column(db.String(20))
    delivery_method = db.Column(db.String(10))
    call_id = db.Column(db.String(100))
    rec_url = db.Column(db.String(500))
    transcript = db.Column(db.Text)  # תמלול אוטומטי (בלי חשיבה) של ההודעה, מתמלא ברקע אחרי השמירה
    status = db.Column(db.String(30), default='new')
    admin_note = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # 'ivr' (ברירת מחדל, הודעה קולית משלוחת "השארת הודעה למנהל") או
    # 'institution_contact' (טופס "צור קשר" בממשק ניהול מוסד - אין rec_url,
    # אז חייבים דגל נפרד כדי שלא ייפלו תחת הסינון שמסתיר "שריונים ריקים")
    source = db.Column(db.String(30), default='ivr')


class ManuscriptPage(db.Model):
    """דף כתב-יד שהתקבל במייל - עותק מקביל ובלתי-תלוי לגמרי בצנרת ה-OCR
    (OcrResult). המטרה: נציג צוות פותח את התמונה, מקריא את הטקסט בקול, ומסמן
    עיצוב (מודגש/קו תחתון/כותרת) תוך כדי ההקראה עם כפתורים - ראו routes/dictate.py.
    שלב א' (נוכחי): רץ בשקט לגמרי במקביל ל-OCR, הלקוח לא נחשף לזה בשום צורה.
    """
    __tablename__ = 'manuscript_pages'

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    original_filename = db.Column(db.String(255))
    file_path = db.Column(db.String(512))  # נתיב מקומי היסטורי - לא אמין לבדו (ראו file_data למטה)
    # תוכן הקובץ עצמו, שמור ב-DB (לא רק בדיסק המקומי) - קריטי ב-Railway (ובכל
    # מארח קונטיינרים אפמרי דומה): הדיסק המקומי מתאפס בכל דיפלוי/הפעלה מחדש
    # של הקונטיינר, אז file_path לבדו לא שורד דיפלוי. file_data הוא מקור
    # האמת לתצוגת הכתב-יד בסטודיו (ראה routes/dictate.py._manuscript_data_uri) -
    # file_path נשאר רק לתאימות לאחור/דיבוג.
    file_data = db.Column(db.LargeBinary, nullable=True)
    status = db.Column(db.String(20), default='pending', index=True)
    # pending -> ממתין להקלטה
    # recording -> נציג פתח את הדף ומקליט/עורך כרגע (claimed_by נעול)
    # processing -> אודיו הועלה, מחכה לתמלול (לפי engine) ולבניית התוכן מהקטעים
    # review -> תומלל בהצלחה, ממתין לאישור/שליחה של הנציג
    # error -> תמלול נכשל
    engine = db.Column(db.String(20), nullable=True)  # 'gemini' | 'openai' - איזה מנוע תימלל את ההקלטה הזו (לצורך השוואה)
    content = db.Column(db.JSON, nullable=True)  # [{heading: bool, runs: [{text, bold, underline}, ...]}, ...]
    docx_filename = db.Column(db.String(255), nullable=True)  # קובץ ה-Word המוכן, בתוך static/fax_tmp
    claimed_by = db.Column(db.String(100), nullable=True)  # username של הנציג שפתח את הדף (נעילה רכה)
    claimed_at = db.Column(db.DateTime, nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    # השהיית הקראה ארוכה (status='paused'): מה שהוקרא עד עכשיו כבר תומלל ושמור
    # ב-content, והסימניה מראה מאיפה להמשיך. בהמשך ההקראה הטקסט החדש מתווסף אחרי
    # הקיים (routes/dictate.py._merge_content).
    bookmark_page = db.Column(db.Integer, nullable=True)      # מספר העמוד בקובץ כולו (מ-1)
    bookmark_note = db.Column(db.Text, nullable=True)         # הערה חופשית, למשל "באמצע הפסקה השנייה"
    paused_at = db.Column(db.DateTime, nullable=True)
    dictation_sessions = db.Column(db.Integer, default=0)     # כמה הקראות נפרדות חוברו לדף הזה
    sent_to = db.Column(db.String(255), nullable=True)
    # ערוץ המסירה בפועל של ה-Word המוכן: 'email' (ל-sent_to, כתובת מייל) או
    # 'fax' (ל-sent_to, מספר טלפון) - נבחר אוטומטית ב-routes/dictate.py.send():
    # מייל אם קיים ללקוח, אחרת פקס אם יש טלפון (ראה Customer.email/phone),
    # ותמיד None/ריק ללקוחות מוסד (הם לא צריכים מסירה active כלל - מוצג
    # ישירות בתיק הלקוח שלהם באתר, ראה routes/institution_students.py).
    sent_via = db.Column(db.String(10), nullable=True)
    # מעקב סטטוס שליחת פקס (אותם שדות בדיוק כמו Recording.fax_campaign_id/
    # fax_status/fax_status_note, ראה services/transcribe.py.send_pdf_fax +
    # handle_fax_delivery_webhook, שמעודכן דרך CampaignId - לא ספציפי לטבלה).
    fax_campaign_id = db.Column(db.String(64), nullable=True, index=True)
    fax_status = db.Column(db.String(32), nullable=True)
    fax_status_note = db.Column(db.Text, nullable=True)
    # שלב ב' - תמחור: מחושבים ונשמרים רק בפועל בעת שליחה מוצלחת (routes/dictate.py:send),
    # לפי ההגדרות price_per_manuscript_char_unit / manuscript_char_unit_size (routes/admin.py).
    # לפני שליחה השדות האלה נשארים 0/ריק - התשלום לא יורד ללקוח לפני אישור סופי ושליחה בפועל.
    char_count = db.Column(db.Integer, default=0)
    cost = db.Column(db.Float, default=0.0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # שלב ג' - "הגהה חוזרת" (גרסה ישנה, לא בשימוש יותר לכתיבה): אחרי שהדף
    # נשלח ללקוח, הלקוח יכול לתקן ולשלוח את הקובץ המתוקן בחזרה במייל (ראה
    # כפתור ב-_send_manuscript_email וההוק ב-routes/email_inbound.email_inbound).
    # השדות האלה הוחלפו במודל ProofingRound למטה (שתומך בכמה סבבי הגהה
    # נפרדים על אותו כתב-יד, כל אחד עם שעון/חיוב משלו) - נשארים כאן רק
    # מטעמי תאימות לאחור/היסטוריה (מיגרציה חד-פעמית מעבירה נתונים ישנים
    # מכאן ל-proofing_rounds, ראה app.py._migrate_db). קוד חדש לא צריך
    # לקרוא/לכתוב לשדות האלה - להשתמש ב-page.proofing_rounds במקום.
    proof_status = db.Column(db.String(20), nullable=True, index=True)
    proof_file_data = db.Column(db.LargeBinary, nullable=True)
    proof_original_filename = db.Column(db.String(255), nullable=True)
    proof_requested_at = db.Column(db.DateTime, nullable=True)
    proof_completed_at = db.Column(db.DateTime, nullable=True)
    proof_cost = db.Column(db.Float, default=0.0)
    proof_final_file_data = db.Column(db.LargeBinary, nullable=True)
    proof_final_filename = db.Column(db.String(255), nullable=True)
    proof_edited_content = db.Column(db.JSON, nullable=True)

    customer = db.relationship('Customer', backref='manuscript_pages')


class ProofingRound(db.Model):
    """סבב הגהה בודד על כתב-יד (ManuscriptPage) - אפשר כמה סבבים נפרדים על
    אותו כתב-יד לאורך זמן (למשל אם הלקוח שולח עוד תיקונים בהמשך אחרי סבב
    קודם שכבר הושלם), כל אחד עם שעון וחיוב נפרדים לגמרי - ראה
    routes/dictate.py (studio_proof וכל שאר ה-routes תחת /proof/<round_id>/...).
    נוצר אוטומטית מתוך routes/email_inbound.py כשמתקבלת תגובת הגהה
    (_is_proofing_reply). התיקון עצמו יכול להגיע כקובץ Word (אם ללקוח יש
    מחשב) או כתמונה/PDF (אם תיקן בעט על דף מודפס וצילם/סרק).
    חיוב: לפי דקות עבודה בפועל (שעון עצר שהנציג מפעיל/עוצר ב-proof_studio.html,
    ראה timer_started_at/timer_accumulated_seconds) כפול המחיר-לדקה בהגדרות
    (price_manuscript_proofing) - לא מחיר קבוע לסבב."""
    __tablename__ = 'proofing_rounds'

    id = db.Column(db.Integer, primary_key=True)
    manuscript_page_id = db.Column(db.Integer, db.ForeignKey('manuscript_pages.id'), nullable=False, index=True)
    status = db.Column(db.String(20), default='pending', index=True)  # pending -> done

    customer_file_data = db.Column(db.LargeBinary, nullable=True)  # מה שהלקוח שלח בחזרה (Word/תמונה/PDF)
    customer_file_filename = db.Column(db.String(255), nullable=True)
    requested_at = db.Column(db.DateTime, default=datetime.utcnow)  # מתי התקבל הסבב מהלקוח
    completed_at = db.Column(db.DateTime, nullable=True)  # מתי הנציג סיים וחויב הלקוח

    # שעון עצר החיוב-לפי-דקה (ראה routes/dictate.py proof_timer_start/stop):
    # timer_started_at != None כשהשעון רץ כרגע; timer_accumulated_seconds
    # צובר את סך הזמן מכל מקטעי הפעלה/עצירה קודמים (לא כולל מקטע רץ נוכחי).
    timer_started_at = db.Column(db.DateTime, nullable=True)
    timer_accumulated_seconds = db.Column(db.Float, default=0.0)

    edited_content = db.Column(db.JSON, nullable=True)  # תוכן ההגהה כפי שנערך בעורך המובנה בדפדפן
    final_file_data = db.Column(db.LargeBinary, nullable=True)  # קובץ ה-Word הסופי (נשלח ללקוח אם התבקש)
    final_filename = db.Column(db.String(255), nullable=True)
    cost = db.Column(db.Float, default=0.0)  # מחושב ונשמר רק בעת סיום מוצלח (proof_complete)
    sent_via = db.Column(db.String(10), nullable=True)  # 'email' / 'fax' - ראה ManuscriptPage.sent_via
    sent_to = db.Column(db.String(255), nullable=True)  # כתובת מייל או מספר טלפון בפועל
    fax_campaign_id = db.Column(db.String(64), nullable=True, index=True)
    fax_status = db.Column(db.String(32), nullable=True)
    fax_status_note = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    manuscript_page = db.relationship('ManuscriptPage', backref=db.backref('proofing_rounds', order_by='ProofingRound.created_at'))


class IncomingFax(db.Model):
    """פקס נכנס גולמי שהתקבל דרך מודול 'קבלת פקסים' של ימות המשיח (מוגדר
    לשלוח את הפקס במייל לכתובת ייעודית - ראה routes/email_inbound.py.
    FAX_INBOUND_EMAIL/_handle_incoming_fax). בניגוד לתגובת הגהה במייל, אין
    כאן שום נושא/כתובת-שולח מזהה - לכן הפקס נשמר "לא משויך" (status=pending)
    ונציג משייך אותו ידנית (שיוך אנושי לגמרי, ללא OCR אוטומטי - ראה
    routes/dictate.py fax_inbox/fax_assign_*) לפי מה שכתוב בעמוד הראשון של
    הפקס עצמו (טלפון + קוד אישי - ראה Customer.fax_code): או ככתב יד חדש
    להקראה, או כסבב הגהה חדש על כתב יד קיים. שימושי רק בעולם הקראת כתבי היד
    - לא קשור לתמלול/OCR הרגיל."""
    __tablename__ = 'incoming_faxes'

    id = db.Column(db.Integer, primary_key=True)
    received_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    from_email = db.Column(db.String(255), nullable=True)  # כתובת ה"שולח" בפועל של המייל שימות שלחה - לרוב לא שימושי לזיהוי לקוח, רק לדיבוג
    raw_subject = db.Column(db.String(500), nullable=True)
    filename = db.Column(db.String(255), nullable=True)
    file_data = db.Column(db.LargeBinary, nullable=True)

    status = db.Column(db.String(20), default='pending', index=True)  # pending -> assigned / ignored
    assigned_customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=True, index=True)
    assigned_manuscript_page_id = db.Column(db.Integer, db.ForeignKey('manuscript_pages.id'), nullable=True)
    assigned_proofing_round_id = db.Column(db.Integer, db.ForeignKey('proofing_rounds.id'), nullable=True)
    assigned_at = db.Column(db.DateTime, nullable=True)
    assigned_by = db.Column(db.String(100), nullable=True)  # username הנציג ששייך/התעלם
    note = db.Column(db.String(500), nullable=True)  # לדוגמה "עמוד ריק" / "לא קריא" בעת התעלמות

    customer = db.relationship('Customer', foreign_keys=[assigned_customer_id])
    manuscript_page = db.relationship('ManuscriptPage', foreign_keys=[assigned_manuscript_page_id])
    proofing_round = db.relationship('ProofingRound', foreign_keys=[assigned_proofing_round_id])


class OcrResult(db.Model):
    __tablename__ = 'ocr_results'

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    original_filename = db.Column(db.String(255))
    original_file_path = db.Column(db.String(512))  # נתיב לקובץ המקורי
    ocr_text = db.Column(db.Text)
    char_count = db.Column(db.Integer, default=0)
    cost = db.Column(db.Float, default=0.0)
    engine = db.Column(db.String(20), default='gemini')
    status = db.Column(db.String(20), default='completed')  # completed / error / pending_payment / queued_maintenance
    delivered_to = db.Column(db.String(255), nullable=True)  # כתובת מייל לשליחה כשתשלים תשלום
    expires_at = db.Column(db.DateTime, nullable=True)  # לתוצאות pending_payment - 72 שעות
    # גיבוי בייטים של קובץ התמונה/PDF, לתקופה שבה הוא ממתין ב"מצב תחזוקה"
    # (status='queued_maintenance') - אותה בעיה בדיוק כמו Recording.file_data:
    # original_file_path מצביע על דיסק מקומי שנמחק בכל דפלוי. נמחק אוטומטית
    # כשמשחררים את התור (ראה routes/email_inbound.resume_queued_ocr).
    file_data = db.Column(db.LargeBinary, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    customer = db.relationship('Customer', backref=db.backref('ocr_results', lazy=True))


class ActiveJob(db.Model):
    """שורה = עבודת רקע אחת שרצה ממש עכשיו (תמלול שיחה/OCR/הקראת כתב יד/
    תלמיד מוסד) - לצורך מסך "פעילות מערכת" (/admin/maintenance, ראה
    services/job_tracker.py). נוצרת כשעבודה מתחילה, נמחקת כשהיא מסתיימת.
    חייבת להיות ב-DB (לא רק זיכרון של תהליך אחד) כי יש כמה worker processes
    של gunicorn במקביל - זה המקור היחיד שרואה את כולם ביחד."""
    __tablename__ = 'active_jobs'

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(30), nullable=False, index=True)
    label = db.Column(db.String(255), nullable=True)
    started_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class PendingFileChoice(db.Model):
    """קובץ תמונה/PDF שהגיע במייל בלי שהלקוח כתב בנושא "רגיל" (זיהוי OCR
    אוטומטי) או "מקצועי" (קלדנות דיגיטלית). הקובץ נשמר כאן (בייטים ב-DB -
    הדיסק המקומי מתאפס בכל דיפלוי) והלקוח מקבל מייל עם שני כפתורים; רק
    אחרי שבחר (token סודי בקישור) הקובץ באמת נשלח לעיבוד ומחויב. ראה
    routes/email_inbound.py (_hold_image_for_choice / email_choice)."""
    __tablename__ = 'pending_file_choices'

    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    sender_email = db.Column(db.String(255))
    original_filename = db.Column(db.String(255))
    file_data = db.Column(db.LargeBinary, nullable=True)  # מתרוקן אחרי שהטיפול התחיל
    status = db.Column(db.String(20), default='pending', index=True)  # pending / processed / expired
    chosen_mode = db.Column(db.String(10), nullable=True)  # regular / pro
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=True)
    chosen_at = db.Column(db.DateTime, nullable=True)

    customer = db.relationship('Customer')


class ProcessedWebhook(db.Model):
    """מונע עיבוד כפול כאשר SendGrid שולח את אותו webhook יותר מפעם אחת (retry)"""
    __tablename__ = 'processed_webhooks'

    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.String(255), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ConversationThread(db.Model):
    """שיחה בודדת (thread) בהתכתבות מייל עם לקוח. ללקוח יכולות להיות כמה שיחות
    נפרדות במקביל - כל אחת מוצגת בנפרד בממשק, לא מעורבבת יחד."""
    __tablename__ = 'conversation_threads'

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    customer = db.relationship('Customer', backref='threads')


class CustomerMessage(db.Model):
    """הודעה בודדת בתוך שיחה (ConversationThread). direction='out' - המנהל
    שלח, direction='in' - תגובת הלקוח שהתקבלה במייל. is_read מסמן הודעות
    נכנסות שהמנהל עוד לא צפה בהן (לצורך התראה בעמוד הודעות למנהל)."""
    __tablename__ = 'customer_messages'

    id = db.Column(db.Integer, primary_key=True)
    thread_id = db.Column(db.Integer, db.ForeignKey('conversation_threads.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    direction = db.Column(db.String(10), nullable=False)  # 'out' | 'in'
    body = db.Column(db.Text, nullable=False)
    subject = db.Column(db.String(500), nullable=True)   # שורת הנושא של מייל נכנס (לקוחות כותבים לפעמים רק שם)
    # ברירת המחדל True מתאימה ל-direction='out' (הודעת מנהל - "נקראה" מטבעה).
    # כל יצירה של הודעה נכנסת (direction='in') חייבת להעביר is_read=False
    # במפורש, אחרת היא תיווצר כבר "נקראה" ולעולם לא תפעיל התראה - בדיוק הבאג
    # שנמצא ותוקן ב-general_inbox() (routes/admin.py).
    is_read = db.Column(db.Boolean, default=True)   # הודעה נכנסת: False עד שמסמנים "טופל" (עם הסבר)
    handled_note = db.Column(db.Text)                # מה נעשה - נכתב בלחיצה על "טופל"
    handled_at = db.Column(db.DateTime)
    message_id = db.Column(db.String(255))  # Message-ID שקבענו לעצמנו, לשרשור אמיתי (In-Reply-To/References)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    customer = db.relationship('Customer', backref='messages')
    thread = db.relationship('ConversationThread', backref=db.backref('messages', order_by='CustomerMessage.created_at'))


class CallLog(db.Model):
    """רישום כל שיחה נכנסת (התחלה/סיום) - לצורך דוחות פילוח שיחות לפי תאריך.
    נכתב ע"י שירות ה-IVR (yemot-router2) דרך /api/call/start ו-/api/call/end.
    started_at/ended_at נשמרים ב-UTC; ההמרה לשעון ישראל נעשית בזמן קריאה בלבד."""
    __tablename__ = 'call_logs'

    id = db.Column(db.Integer, primary_key=True)
    call_id = db.Column(db.String(100), unique=True, nullable=False, index=True)
    phone = db.Column(db.String(20), nullable=False, index=True)
    started_at = db.Column(db.DateTime, nullable=False, index=True)
    ended_at = db.Column(db.DateTime, nullable=True)
    duration_seconds = db.Column(db.Integer, nullable=True)


class NedarimMessage(db.Model):
    """הודעה שנשלחה להנהלה דרך נדרים פלוס ("הודעות לגבאי" - Action=GetUserMessage).
    נמשכת אוטומטית בערך כל 10 דקות (services/nedarim_messages.py), ומוצגת בלשונית
    "נדרים פלוס" בהודעות למנהל. חדשה עד שמסמנים "טופל" עם הסבר."""
    __tablename__ = 'nedarim_messages'
    id = db.Column(db.Integer, primary_key=True)
    nedarim_id = db.Column(db.BigInteger, unique=True, nullable=False, index=True)   # ID בנדרים פלוס
    send_date = db.Column(db.String(40))          # תאריך השליחה כפי שנדרים פלוס מחזירים
    client_name = db.Column(db.String(200))
    client_phone = db.Column(db.String(40))
    client_address = db.Column(db.String(300))
    client_id = db.Column(db.String(40))          # מזהה תורם בנדרים פלוס
    message = db.Column(db.Text)
    masof_name = db.Column(db.String(200))
    record_file = db.Column(db.String(100))       # מזהה הקלטה, אם נשלחה הודעה קולית
    is_read = db.Column(db.Boolean, default=False)
    handled_note = db.Column(db.Text)
    handled_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class NedarimCommand(db.Model):
    """פקודת ניהול שנשלחה מעמדת נדרים פלוס כ"הודעה לגבאי" (services/nedarim_commands.py).
    התוצאה נשמעת בטלפון, בתפריט המנהל ← 6."""
    __tablename__ = 'nedarim_commands'
    id = db.Column(db.Integer, primary_key=True)
    nedarim_message_id = db.Column(db.Integer, index=True)    # NedarimMessage.id
    action = db.Column(db.Integer)                             # קוד הפעולה (שורה 2)
    params = db.Column(db.Text)                                # JSON - השורות שאחרי קוד הפעולה
    status = db.Column(db.String(20))                          # done / failed / rejected / undone
    result = db.Column(db.Text)                                # התוצאה בעברית (להקראה)
    undo = db.Column(db.Text)                                  # JSON - מה צריך כדי לבטל
    heard = db.Column(db.Boolean, default=False)               # הושמע כבר בטלפון
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class GeneralInboxMessage(db.Model):
    """שרשור פנייה מגורם שלא זוהה כלקוח רשום (לא נמצא מספר טלפון בנושא שתואם
    ללקוח קיים) - מקביל ל-ConversationThread, אבל מזוהה לפי כתובת מייל בלבד
    (אין customer_id) כדי שגם מי שעדיין לא לקוח רשום יוכל לקבל תשובה במייל
    עם שרשור אמיתי (Message-ID/In-Reply-To), בדיוק כמו שיחה עם לקוח. is_read
    מסמן אם יש בשרשור הזה תוכן חדש שהמנהל עוד לא צפה בו."""
    __tablename__ = 'general_inbox_messages'

    id = db.Column(db.Integer, primary_key=True)
    from_email = db.Column(db.String(255), nullable=False, index=True)
    subject = db.Column(db.String(500))
    is_read = db.Column(db.Boolean, default=False)   # False עד שמסמנים "טופל" (צפייה/תשובה לא מנקות)
    handled_note = db.Column(db.Text)                 # מה נעשה - נכתב בלחיצה על "טופל"
    handled_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, index=True)


class InboxMessage(db.Model):
    """הודעה בודדת בתוך שרשור GeneralInboxMessage. direction='in' - מהשולח
    החיצוני, direction='out' - תגובת המנהל. אותו עיקרון בדיוק כמו
    CustomerMessage, רק ששייכת לשרשור אנונימי (לפי מייל) ולא ללקוח רשום."""
    __tablename__ = 'inbox_messages'

    id = db.Column(db.Integer, primary_key=True)
    thread_id = db.Column(db.Integer, db.ForeignKey('general_inbox_messages.id'), nullable=False, index=True)
    direction = db.Column(db.String(10), nullable=False)  # 'out' | 'in'
    body = db.Column(db.Text, nullable=False)
    message_id = db.Column(db.String(255))  # רק להודעות 'out' - לשרשור אמיתי מול תגובות עתידיות
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    thread = db.relationship('GeneralInboxMessage', backref=db.backref('messages', order_by='InboxMessage.created_at'))


class StudentLinkRequest(db.Model):
    """בקשת מוסד לצרף כתלמיד לקוח שכבר קיים במערכת (עם טלפון קיים). הלקוח חייב
    לאשר (קישור במייל), או - אם אין לו מייל - מנהל המערכת מאשר ידנית
    (needs_admin). רק אחרי אישור הלקוח הופך לתלמיד של המוסד; היתרה וההיסטוריה
    שלו נשמרות והיתרה הקיימת נחשבת כסף שלו (ראה Customer.self_funded)."""
    __tablename__ = 'student_link_requests'

    id = db.Column(db.Integer, primary_key=True)
    institution_id = db.Column(db.Integer, db.ForeignKey('institutions.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    token = db.Column(db.String(64), unique=True, nullable=False, index=True)
    display_name = db.Column(db.String(100), nullable=True)   # השם שהמוסד נתן לתלמיד
    status = db.Column(db.String(12), default='pending', index=True)  # pending / approved / declined / cancelled / expired
    needs_admin = db.Column(db.Boolean, default=False)         # אין מייל ללקוח - אישור ע"י מנהל המערכת
    sent_to = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=True)
    responded_at = db.Column(db.DateTime, nullable=True)

    institution = db.relationship('Institution')
    customer = db.relationship('Customer')


# --------------------------------------------------------------------------
# מעקב Customer.self_funded: כל הפחתת יתרה (צריכה/הורדה) יורדת קודם מחלק המוסד,
# ורק מה שמעבר לו מחלק התלמיד. נעשה ברמת ה-session כדי לתפוס את כל נקודות
# החיוב במערכת (תמלול, OCR, כתבי יד, הגהות...) בלי לגעת בכל אחת מהן. כשהקוד
# עצמו משנה את self_funded באותה פעולה (טעינה עצמית) - לא מתערבים.
# --------------------------------------------------------------------------
from sqlalchemy import event as _sa_event, inspect as _sa_inspect
from sqlalchemy.orm import Session as _SASession


@_sa_event.listens_for(Recording.status, 'set')
def _recording_status_at(target, value, oldvalue, initiator):
    """כל שינוי סטטוס של הקלטה - נרשם מתי (services/stuck_watch מודד "תקועה" מהרגע הזה,
    לא מרגע ההקלטה: הקלטה שחיכתה שעות לתשלום ושוחררה עכשיו - לא תקועה)."""
    if value != oldvalue:
        target.status_at = datetime.utcnow()


@_sa_event.listens_for(InstitutionUpload.status, 'set')
def _upload_status_at(target, value, oldvalue, initiator):
    if value != oldvalue:
        target.status_at = datetime.utcnow()


@_sa_event.listens_for(_SASession, 'before_flush')
def _track_self_funded(session, flush_context, instances):
    for obj in list(session.dirty):
        if not isinstance(obj, Customer):
            continue
        try:
            st = _sa_inspect(obj)
            bh = st.attrs.balance.history
            if not (bh.has_changes() and bh.deleted and bh.added):
                continue
            if st.attrs.self_funded.history.has_changes():
                continue
            old, new = float(bh.deleted[0] or 0), float(bh.added[0] or 0)
            cur = float(obj.self_funded or 0)
            if new >= old or cur <= 0:
                continue
            inst_part = max(0.0, old - cur)
            take_from_self = max(0.0, (old - new) - inst_part)
            obj.self_funded = round(max(0.0, min(cur - take_from_self, max(new, 0.0))), 2)
        except Exception:
            continue


class CustomerPhone(db.Model):
    """מספר טלפון נוסף של לקוח קיים (ראה Customer.extra_phones). בכל מקום שמזהים
    לקוח לפי טלפון, המספר הזה מזוהה כמו המספר הראשי של הלקוח. email/fax/
    delivery_method אופציונליים ופעילים רק כש-Customer.phones_separate דלוק."""
    __tablename__ = 'customer_phones'

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    phone = db.Column(db.String(20), unique=True, nullable=False, index=True)
    label = db.Column(db.String(60), nullable=True)           # למשל "אשתי"
    email = db.Column(db.String(200), nullable=True)
    fax = db.Column(db.String(20), nullable=True)
    delivery_method = db.Column(db.String(10), nullable=True)  # email / fax; ריק = כמו של הלקוח
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class MessageAttachment(db.Model):
    """קובץ שצורף למייל שנכנס כהודעה (לתיבה הכללית או לשיחה עם לקוח) - למשל
    לקוח ששלח כתב יד בלי לכתוב נושא. נשמרים רק תמונות, PDF ו-ZIP, כדי שהמנהל
    יוכל להעביר אותם להקראה בלחיצה (services/manuscript_merge.py).
    בדיוק אחד מ-inbox_message_id / customer_message_id מלא (בלי FK - נמחק ידנית
    יחד עם השרשור, ומועבר כשמשייכים שרשור מהתיבה הכללית ללקוח)."""
    __tablename__ = 'message_attachments'

    id = db.Column(db.Integer, primary_key=True)
    inbox_message_id = db.Column(db.Integer, nullable=True, index=True)
    customer_message_id = db.Column(db.Integer, nullable=True, index=True)
    filename = db.Column(db.String(255))
    content_type = db.Column(db.String(100))
    size = db.Column(db.Integer)
    file_data = db.Column(db.LargeBinary)
    manuscript_page_id = db.Column(db.Integer, nullable=True)  # אם כבר הועבר להקראה
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class VoiceMessage(db.Model):
    """הודעה קולית ללקוח. בכניסה למערכת הוא שומע רק הכרזה "יש לך הודעה ממתינה בשלוחה 9"
    (repeat_times = בכמה כניסות), וההודעה עצמה נשמעת בשלוחה 9. customer_id ריק = הודעה תפוצתית לכל הלקוחות הרשומים.
    kind: 'file' - קובץ שמע שהועלה לימות (yemot_path), 'tts' - טקסט בהקראה ממוחשבת של ימות."""
    __tablename__ = 'voice_messages'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=True, index=True)
    kind = db.Column(db.String(10), nullable=False, default='tts')
    text = db.Column(db.Text)                 # לטקסט בהקראה / תיאור קצר לקובץ
    yemot_path = db.Column(db.String(200))    # למשל /voice_messages/12.wav
    file_data = db.Column(db.LargeBinary)     # עותק ה-WAV (גיבוי, ולהשמעה בממשק)
    active = db.Column(db.Boolean, default=True, nullable=False)
    repeat_times = db.Column(db.Integer, default=1)   # כמה כניסות הלקוח ישמע אותה (1 = פעם אחת)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class VoiceTemplate(db.Model):
    """תבנית הודעה קולית - כללית לכל הלקוחות (לא לפי לקוח). טקסט, או הקלטה (file_data:
    מהקריין, מקובץ שהועלה או מהקלטה בממשק) - כך אפשר להשתמש שוב באותה הקלטה אצל לקוח אחר."""
    __tablename__ = 'voice_templates'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120))
    text = db.Column(db.Text)
    file_data = db.Column(db.LargeBinary)      # WAV מוכן (8kHz) - None = תבנית טקסט
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class VoiceMessageHeard(db.Model):
    """מי שמע איזו הודעה: הכרזה בכניסה (announced) והאזנה להודעה עצמה בשלוחה 9 (listened_at)."""
    __tablename__ = 'voice_message_heard'
    id = db.Column(db.Integer, primary_key=True)
    message_id = db.Column(db.Integer, db.ForeignKey('voice_messages.id', ondelete='CASCADE'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, nullable=False, index=True)
    phone = db.Column(db.String(20))
    heard_at = db.Column(db.DateTime, default=datetime.utcnow)
    times = db.Column(db.Integer, default=1)          # (ישן) כמה פעמים שמע אותה עד הסוף בכניסה
    announced = db.Column(db.Integer, default=0)      # כמה פעמים שמע בכניסה "יש לך הודעה ממתינה בשלוחה 9"
    listened_at = db.Column(db.DateTime)              # מתי האזין להודעה עצמה (שלוחה 9; לפני כן - בכניסה)
    __table_args__ = (db.UniqueConstraint('message_id', 'customer_id', name='uq_voice_heard'),)


class NarratorClip(db.Model):
    """הקראה שהופקה בקריין (או קובץ שהועלה) עבור הודעת מערכת בימות - ראה services/narrator.py.
    backup_audio - ההקלטה שהייתה בימות לפני ההחלפה (לשחזור)."""
    __tablename__ = 'narrator_clips'
    id = db.Column(db.Integer, primary_key=True)
    msg_num = db.Column(db.Integer, nullable=False, index=True)
    text = db.Column(db.Text)
    voice = db.Column(db.String(30))
    source = db.Column(db.String(10), default='tts')      # tts / upload
    audio = db.Column(db.LargeBinary)                       # WAV מונו 8kHz - מה שעולה לימות
    duration = db.Column(db.Float)
    backup_audio = db.Column(db.LargeBinary)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    uploaded_at = db.Column(db.DateTime)
    restored_at = db.Column(db.DateTime)


class SystemMessage(db.Model):
    """נוסח הודעה שהמערכת הטלפונית משמיעה (הרשימה המלאה: services/message_catalog.py).
    recorded - יש הקלטה בימות (/הודעות מערכת/NNN/000.wav); אחרת ימות מקריאים את text."""
    __tablename__ = 'system_messages'
    num = db.Column(db.Integer, primary_key=True)
    text = db.Column(db.Text)
    default_text = db.Column(db.Text)
    context = db.Column(db.String(200))
    kind = db.Column(db.String(10))
    recorded = db.Column(db.Boolean, default=False, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# ---------------------------------------------------------------------------
# מיילים לאחרים (שלוחה 1 ← 6): הלקוח מקליט הודעה, היא מתומללת ונשלחת במייל לאיש קשר.
# תגובות של הנמען (מענה למייל) נשמרות בחשבון הלקוח ומוקראות לו בטלפון. services/customer_mail.py
# ---------------------------------------------------------------------------
class CustomerContact(db.Model):
    __tablename__ = 'customer_contacts'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    name = db.Column(db.String(120))
    email = db.Column(db.String(200), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class OutgoingEmail(db.Model):
    __tablename__ = 'outgoing_emails'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    recording_id = db.Column(db.Integer, nullable=True)       # Recording (בשביל קישור ההאזנה)
    ref = db.Column(db.String(12), unique=True, index=True)   # מזהה ההודעה
    thread_ref = db.Column(db.String(12), index=True)         # מספר השרשור שבנושא המייל (מס׳ ...) - לשיוך תגובות
    in_reply_to_id = db.Column(db.Integer, nullable=True)     # EmailReply שהלקוח ענה עליו (שרשור)
    to_email = db.Column(db.String(200), nullable=False)
    to_name = db.Column(db.String(120))
    transcript = db.Column(db.Text)
    duration_seconds = db.Column(db.Integer, default=0)
    cost = db.Column(db.Float, default=0.0)
    status = db.Column(db.String(20), default='processing')  # processing / sent / failed
    error = db.Column(db.Text)
    sent_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class EmailReply(db.Model):
    __tablename__ = 'email_replies'
    id = db.Column(db.Integer, primary_key=True)
    outgoing_id = db.Column(db.Integer, db.ForeignKey('outgoing_emails.id'), nullable=False, index=True)
    customer_id = db.Column(db.Integer, nullable=False, index=True)
    from_email = db.Column(db.String(200))
    body = db.Column(db.Text)
    message_id = db.Column(db.String(300))                    # Message-ID של התגובה - כדי שמענה ימשיך את השרשור ב-Gmail
    heard_at = db.Column(db.DateTime)                          # None = עוד לא נשמעה בטלפון
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


# ---------------------------------------------------------------------------
# משימות / תזכורות (שלוחה 1 ← 5): הלקוח מקליט משימה ואומר בדיבור מתי לקבל תזכורת.
# התזכורת נשלחת במייל / בפקס / בצינתוק (+ הקראה בכניסה למערכת). services/tasks.py
# ---------------------------------------------------------------------------
class CustomerTask(db.Model):
    __tablename__ = 'customer_tasks'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False, index=True)
    recording_id = db.Column(db.Integer, nullable=True)
    transcript = db.Column(db.Text)                 # מה שהלקוח אמר (מלא)
    text = db.Column(db.Text)                       # תוכן המשימה (בלי הוראות הזמן)
    duration_seconds = db.Column(db.Integer, default=0)
    due_at = db.Column(db.DateTime, index=True)     # UTC - מועד השליחה הבא
    recurrence = db.Column(db.String(10), default='none')   # none / daily / weekly / monthly
    channel = db.Column(db.String(30))              # email / fax / tzintuk, או שילוב: email,tzintuk / fax,tzintuk
    target = db.Column(db.String(200))              # כתובת מייל / מספר פקס
    status = db.Column(db.String(20), default='draft')      # draft / active / done / cancelled
    cost = db.Column(db.Float, default=0.0)
    sent_count = db.Column(db.Integer, default=0)
    last_sent_at = db.Column(db.DateTime)
    last_error = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


# ---------------------------------------------------------------------------
# משימות למנהל (לוח שנה / לו"ז) - services/admin_tasks.py
#   kind='scheduled' - תאריך ושעה חובה. בזמן שלה קופץ חלון בכל עמוד בממשק, ואי אפשר
#                      לסגור אותו עד שמסמנים "בוצע" עם הסבר.
#   kind='reminder'  - בלי תאריך: תזכורת כל X דקות. אפשר לסגור את החלון (חוזרת בפעם הבאה)
#                      או לסמן בוצע (הסבר רשות).
# ---------------------------------------------------------------------------
class AdminTask(db.Model):
    __tablename__ = 'admin_tasks'
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(12), nullable=False, default='scheduled')
    title = db.Column(db.String(200), nullable=False)
    details = db.Column(db.Text)
    due_at = db.Column(db.DateTime, index=True)                 # UTC - משימה מתוזמנת
    interval_minutes = db.Column(db.Integer)                    # תזכורת - כל כמה דקות
    next_remind_at = db.Column(db.DateTime, index=True)         # UTC - מתי התזכורת קופצת שוב
    status = db.Column(db.String(12), nullable=False, default='open', index=True)   # open / done / cancelled
    done_note = db.Column(db.Text)
    done_at = db.Column(db.DateTime)
    source = db.Column(db.String(10), default='web')            # web / phone
    rec_url = db.Column(db.String(500))                         # הקלטה מהטלפון
    customer_id = db.Column(db.Integer, nullable=True)          # קישור ללקוח (רשות)
    category = db.Column(db.String(20), default='general')      # צבע בלוח (admin_tasks.CATEGORIES)
    notified_at = db.Column(db.DateTime)                        # מתי נשלח צינתוק לטלפון המנהל
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class EmailAddress(db.Model):
    """מרשם כתובות המייל: האם מייל באמת נמסר לכתובת (אישור מסירה מ-SendGrid), או נדחה.
    הכתובות עצמן נאספות מכל המערכת (לקוחות, טלפונים נוספים, אנשי קשר, מוסדות) - services/email_registry.py"""
    __tablename__ = 'email_addresses'
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(200), nullable=False, unique=True, index=True)   # תמיד באותיות קטנות
    status = db.Column(db.String(12), nullable=False, default='unknown')       # delivered / bounced / unknown
    delivered_count = db.Column(db.Integer, default=0)
    first_delivered_at = db.Column(db.DateTime)
    last_delivered_at = db.Column(db.DateTime)
    last_event = db.Column(db.String(20))
    last_event_at = db.Column(db.DateTime)
    bounce_reason = db.Column(db.String(300))
    # כתובת שהמנהל הוסיף ידנית (לא קיימת בשום מקום אחר במערכת) - עם שם וטלפון
    manual = db.Column(db.Boolean, default=False)
    name = db.Column(db.String(200))
    phone = db.Column(db.String(40))
    note = db.Column(db.String(300))
    # הבעלים האחרון שנראה במערכת - נשמר לתמיד, גם אם הלקוח מחק/החליף את המייל או נמחק
    owner_type = db.Column(db.String(60))
    owner_name = db.Column(db.String(200))
    owner_phone = db.Column(db.String(40))
    owner_customer_id = db.Column(db.Integer)
    last_seen_at = db.Column(db.DateTime)
    removed_at = db.Column(db.DateTime)        # מתי הכתובת ירדה מהמערכת (נשארת ברשימה)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class AdminTaskLink(db.Model):
    """הודעה (מכל סוג) שצורפה למשימה. משימה אחת יכולה לרכז כמה הודעות וכמה לקוחות -
    למשל כמה לקוחות שביקשו אותו פיתוח, וצריך לחזור לכולם כשהוא מוכן."""
    __tablename__ = 'admin_task_links'
    id = db.Column(db.Integer, primary_key=True)
    task_id = db.Column(db.Integer, nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False)        # phone / inbox / thread / nedarim / institution
    ref_id = db.Column(db.Integer, nullable=False)
    customer_id = db.Column(db.Integer, nullable=True)
    phone = db.Column(db.String(40), nullable=True)
    label = db.Column(db.String(300), nullable=True)       # מי ומה, בקצרה
    url = db.Column(db.String(300), nullable=True)         # חזרה להודעה עצמה
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.Index('ix_task_link_ref', 'kind', 'ref_id'),)


class CustomerAccount(db.Model):
    """פרטי הכניסה של לקוח פרטי לאזור הלקוח (/my). טבלה נפרדת מ-Customer בכוונה: אף מסך
    או API אחר לא טוען/מחזיר את השדות האלה, והם לא ניתנים לעריכה מתוך טופס פרטי לקוח.
    הסיסמה וקודי הכניסה נשמרים רק כגיבוב חד-כיווני."""
    __tablename__ = 'customer_accounts'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id', ondelete='CASCADE'), unique=True, nullable=False, index=True)
    enabled = db.Column(db.Boolean, default=False)                 # סומן ע"י המנהל (במצב "רק מסומנים")
    password_hash = db.Column(db.String(256), nullable=True)
    google_id = db.Column(db.String(100), unique=True, nullable=True)
    google_email = db.Column(db.String(200), nullable=True)
    session_ver = db.Column(db.Integer, default=0)                 # העלאה = ניתוק כל המכשירים
    failed = db.Column(db.Integer, default=0)
    locked_until = db.Column(db.DateTime, nullable=True)
    code_hash = db.Column(db.String(128), nullable=True)           # קוד חד-פעמי (גיבוב בלבד)
    code_purpose = db.Column(db.String(20), nullable=True)         # login / device / email
    code_target = db.Column(db.String(200), nullable=True)         # מייל חדש שמחכה לאימות
    code_expires = db.Column(db.DateTime, nullable=True)
    code_tries = db.Column(db.Integer, default=0)
    last_login_at = db.Column(db.DateTime, nullable=True)
    chat_seen_at = db.Column(db.DateTime, nullable=True)          # עד מתי הלקוח קרא הודעות מהצוות (לתג "צור קשר")
    # אומת בשיחה מאחד ממספרי הטלפון של החשבון (או חשבון ותיק שכבר נכנס) - רק אז אפשר להיכנס אליו מהמייל
    phone_verified_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    customer = db.relationship('Customer', backref=db.backref('account', uselist=False, lazy=True))


class CustomerDevice(db.Model):
    """מכשיר שאומת בקוד למייל - כניסה ממנו בסיסמה לא דורשת שוב קוד (90 יום). בדפדפן נשמר
    רק אסימון אקראי; כאן נשמר רק הגיבוב שלו."""
    __tablename__ = 'customer_devices'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id', ondelete='CASCADE'), nullable=False, index=True)
    token_hash = db.Column(db.String(64), unique=True, nullable=False)
    label = db.Column(db.String(200))
    ip = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_seen = db.Column(db.DateTime, default=datetime.utcnow)
    revoked = db.Column(db.Boolean, default=False)


class CustomerLoginLog(db.Model):
    __tablename__ = 'customer_login_logs'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id', ondelete='CASCADE'), nullable=False, index=True)
    method = db.Column(db.String(20))
    success = db.Column(db.Boolean, default=False)
    ip = db.Column(db.String(64))
    user_agent = db.Column(db.String(200))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class CustomerChargeLog(db.Model):
    """טעינת יתרה באשראי של לקוח פרטי מתוך האזור האישי (אייפרם נדרים פלוס). הזיכוי עצמו - רק
    מעדכון השרת של נדרים (CallBack של העסקה או ה-Webhook של המוסד), פעם אחת בלבד."""
    __tablename__ = 'customer_charge_logs'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id', ondelete='CASCADE'), nullable=False, index=True)
    amount = db.Column(db.Float, nullable=False)
    status = db.Column(db.String(20), default='pending')      # pending / success / failed
    provider_ref = db.Column(db.String(200), nullable=True, index=True)   # מזהה העסקה בנדרים
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # 'iframe' (טעינה ידנית באייפרם) / 'auto' (טעינה אוטומטית מהכרטיס השמור בנדרים)
    kind = db.Column(db.String(10), default='iframe')
    history_id = db.Column(db.String(64), nullable=True, index=True)     # מזהה העסקה בהסטוריה של נדרים (לקבלה)
    receipt_url = db.Column(db.String(500), nullable=True)


class PhoneLinkRequest(db.Model):
    """בקשה מהאזור האישי לצרף מספר טלפון לחשבון. מאושרת רק בשיחה מאותו מספר למערכת הטלפונית
    (המערכת מכריזה על הבקשה, והמתקשר מקיש 1). services/phone_link.py"""
    __tablename__ = 'phone_link_requests'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id', ondelete='CASCADE'), nullable=False, index=True)
    phone = db.Column(db.String(20), nullable=False, index=True)
    status = db.Column(db.String(20), default='pending')     # pending / done / rejected / conflict / expired
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    done_at = db.Column(db.DateTime, nullable=True)


class PortalVerify(db.Model):
    """אימות כניסה / הרשמה לאזור האישי בשיחה למערכת (services/portal_verify.py).
    kind='phone' - נרשם / נכנס עם מספר טלפון: מאשרים בשיחה מהמספר הזה.
    kind='email' - נכנס עם מייל (או Google): מאשרים בשיחה מאחד המספרים של חשבון שרשום עם המייל הזה.
    הבקשה קשורה לדפדפן שפתח אותה (browser_hash) - רק הוא נכנס כשהיא מאושרת."""
    __tablename__ = 'portal_verify'
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(10), nullable=False)
    phone = db.Column(db.String(20), nullable=True, index=True)
    email = db.Column(db.String(200), nullable=True, index=True)
    browser_hash = db.Column(db.String(64), nullable=False)
    status = db.Column(db.String(20), default='pending')     # pending / done / rejected / conflict / expired
    customer_id = db.Column(db.Integer, nullable=True)        # החשבון שאושר
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    done_at = db.Column(db.DateTime, nullable=True)


class TranscriptFolder(db.Model):
    """תיקייה לסידור תמלולים. owner_type: 'c' לקוח פרטי / 'i' מוסד."""
    __tablename__ = 'transcript_folders'
    id = db.Column(db.Integer, primary_key=True)
    owner_type = db.Column(db.String(1), nullable=False)
    owner_id = db.Column(db.Integer, nullable=False, index=True)
    name = db.Column(db.String(80), nullable=False)
    color = db.Column(db.String(12), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class TranscriptMeta(db.Model):
    """שיוך תמלול (הקלטה 'r' / העלאת מוסד 'u') לתיקייה ולתגיות."""
    __tablename__ = 'transcript_meta'
    __table_args__ = (db.UniqueConstraint('owner_type', 'owner_id', 'kind', 'item_id', name='uq_transcript_meta_item'),)
    id = db.Column(db.Integer, primary_key=True)
    owner_type = db.Column(db.String(1), nullable=False)
    owner_id = db.Column(db.Integer, nullable=False, index=True)
    kind = db.Column(db.String(1), nullable=False)
    item_id = db.Column(db.Integer, nullable=False)
    folder_id = db.Column(db.Integer, db.ForeignKey('transcript_folders.id', ondelete='SET NULL'), nullable=True, index=True)
    tags = db.Column(db.JSON, nullable=True)


class AutoTopup(db.Model):
    """טעינה אוטומטית של לקוח פרטי: הכרטיס נשמר רק אצל נדרים פלוס (הוראת קבע מוקפאת), אצלנו רק
    מזהה ההוראה ו-4 ספרות. כשהיתרה יורדת מתחת לסף - חיוב בודד מההוראה (services/auto_topup.py)."""
    __tablename__ = 'auto_topups'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id', ondelete='CASCADE'), nullable=False, unique=True)
    enabled = db.Column(db.Boolean, default=False)
    status = db.Column(db.String(20), default='setup')    # setup / active / failed / off
    keva_id = db.Column(db.String(32), nullable=True)
    last4 = db.Column(db.String(4), nullable=True)
    amount = db.Column(db.Float, default=50)
    threshold = db.Column(db.Float, default=10)
    monthly_cap = db.Column(db.Float, default=300)
    setup_token = db.Column(db.String(64), nullable=True, index=True)
    last_charge_at = db.Column(db.DateTime, nullable=True)
    last_error = db.Column(db.String(300), nullable=True)
    fails = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class TranscribeCompare(db.Model):
    """כלי ההשוואה במנהל: אותה הקלטה במנוע v2 ובמנוע v3 (services/transcribe_v3.py), זה לצד זה."""
    __tablename__ = 'transcribe_compares'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200))
    rec_url = db.Column(db.Text)
    language = db.Column(db.String(10), default='he')
    route = db.Column(db.String(10), nullable=True)          # כפיית מסלול ל-v3 (ריק = אוטומטי)
    status = db.Column(db.String(20), default='running')     # running / done / error
    v2_text = db.Column(db.Text)
    v3_text = db.Column(db.Text)
    v2_seconds = db.Column(db.Float)
    v3_seconds = db.Column(db.Float)
    report = db.Column(db.JSON)                               # לכל קטע: מסלול, נושא, מקורות, תוקן
    options = db.Column(db.JSON)                              # אפשרויות v3: model / slow / clean / brief
    recording_id = db.Column(db.Integer, nullable=True)       # השוואה על הקלטה קיימת - הנגן מההקלטה
    play_path = db.Column(db.Text, nullable=True)             # קובץ שהועלה - עותק בימות לנגן (נטפרי)
    alef_text = db.Column(db.Text, nullable=True)             # התמלול של אלף בוט לאותה הקלטה (הודבק)
    analysis = db.Column(db.JSON, nullable=True)              # ניתוח אוטומטי: מה שונה, מי צודק, מה לשפר
    analysis_status = db.Column(db.String(20), nullable=True)  # running / done / error
    alef_status = db.Column(db.String(20), nullable=True)      # running / done / error - הרצה אוטומטית באלף בוט
    g_text = db.Column(db.Text, nullable=True)                 # מנוע התמלול הייעודי של Google (gemini-3.5-transcribe)
    g_seconds = db.Column(db.Float, nullable=True)
    error = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class AdCampaign(db.Model):
    """פרסום שהמנהל הזין (מודעה, עלון, קמפיין) - לשיוך משוער של לקוחות חדשים לפי תאריך."""
    __tablename__ = 'ad_campaigns'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    kind = db.Column(db.String(40), nullable=True)          # סוג: עיתון, מודעות רחוב, וואטסאפ...
    start_date = db.Column(db.Date, nullable=False, index=True)
    days = db.Column(db.Integer, nullable=False, default=14)  # כמה ימים הפרסום משפיע
    cost = db.Column(db.Float, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
