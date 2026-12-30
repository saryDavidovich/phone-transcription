import os, re, requests, logging, threading, time, math
from services.email_layout import wrap_existing as _email_wrap
from concurrent.futures import ThreadPoolExecutor

_TRANSCRIBE_INBOUND_EMAIL = os.environ.get('TRANSCRIBE_INBOUND_EMAIL', '033131795@sheasystem.com')


def _is_system_inbound_address(email):
    """מונע לולאת מייל עצמית: שליחה לכתובת הקבלה של המערכת עצמה תיקלט חזרה כ-webhook נכנס."""
    return (email or '').strip().lower() == _TRANSCRIBE_INBOUND_EMAIL.strip().lower()


log = logging.getLogger(__name__)

# מקסימום 10 תמלולים במקביל — מגן על rate limits של גמיני
_executor = ThreadPoolExecutor(max_workers=10)

# התקדמות התמלול ללוח החי בממשק: _process מסמן איזו הקלטה רצה בתהליכון הזה,
# ו-_gemini_from_url מעדכן אחוזים אחרי כל חלק של 5 דקות (עדכון קטן וישיר ב-DB).
_progress_local = threading.local()


def _report_progress(pct):
    call_id = getattr(_progress_local, 'call_id', None)
    if not call_id:
        return
    try:
        from app import db
        from sqlalchemy import text
        with db.engine.begin() as conn:
            conn.execute(text('UPDATE recordings SET progress = :p WHERE call_id = :c'),
                         {'p': int(max(0, min(100, pct))), 'c': call_id})
    except Exception as e:
        log.warning(f"progress update failed ({call_id}): {e}")
# תור תמלול — מקסימום 10 במקביל

# תור OCR נפרד — מקסימום 3 לקוחות במקביל (הופחת מ-6: כל תמונה בזום 450% יכולה לצרוך מאות MB-1GB+ בזיכרון)
_ocr_executor = ThreadPoolExecutor(max_workers=3)

# LibreOffice headless צורך הרבה זיכרון (RAM) לכל המרה - מגביל בנפרד מתור התמלול
# (אחרת עד 10 המרות PDF/פקס יכולות לרוץ בו-זמנית בתוך worker אחד ולהתפוצץ בזיכרון)
import threading as _threading
_fax_pdf_semaphore = _threading.Semaphore(2)



def ocr_async(func, *args, **kwargs):
    waiting = _ocr_executor._work_queue.qsize()
    log.info(f"ocr_async: נכנס לתור (ממתינים בתור: {waiting})")
    # original_filename הוא בד"כ הארגומנט השני (ראה קריאות ל-ocr_async ב-
    # routes/email_inbound.py) - נלקח בזהירות (עם ברירת מחדל ריקה) כי זו
    # רק תווית לתצוגה במסך "פעילות מערכת", לא לוגיקה קריטית.
    label = str(args[1]) if len(args) > 1 else ''

    def _run_tracked():
        # רישום ב"פעילות מערכת" ניגש ל-DB ולכן צריך app context (התהליכון ברקע
        # לא יורש אותו). העבודה עצמה (func) פותחת context משלה כמו קודם.
        from app import app as _app
        from services.job_tracker import tracked
        with _app.app_context():
            with tracked('ocr', label=label):
                return func(*args, **kwargs)

    return _ocr_executor.submit(_run_tracked)

MIN_PHONE_RECORDING_SECONDS = 6


def _is_phone_recording_url(url):
    """הקלטה מהטלפון = קובץ בימות המשיח (call2all). הקלטות מייל/דרייב לא נבדקות."""
    return 'call2all.co.il' in (url or '')


_ALEF_RETRY = {}   # call_id -> כמה ניסיונות חוזרים מאוחרים כבר נעשו (אלף בוט לא זמין)
ALEF_NO_SPEECH = '__no_speech__'   # _alefbot_submit: לא נמצא דיבור בהקלטה - לא נשלח לאלף בוט
NO_SPEECH_TEXT = '[לא נמצא דיבור בהקלטה]'
NO_SPEECH_SECONDS = 3.0            # פחות מזה דיבור (צלצולים, "הלו?", שקט) - לא שולחים לתמלול מקצועי


def transcribe_async(call_id, rec_url, customer_id, delivery_method, delivered_to, duration_seconds, transcription_tier='basic', language='he', output_language='he'):
    waiting = _ocr_executor._work_queue.qsize()
    log.info(f"transcribe_async: call_id={call_id} נכנס לתור (ממתינים בתור: {waiting})")
    _executor.submit(
        _process,
        call_id, rec_url, customer_id, delivery_method, delivered_to,
        duration_seconds, transcription_tier, language, output_language,
    )


def transcribe_manager_message_async(msg_id, rec_url):
    """מתמלל ברקע הודעה שהושארה למנהל דרך שלוחה 9 - thinking_budget=0 (כמו בכל
    מקום אחר במערכת), כדי שהמנהל יראה תקציר טקסטואלי בלי לפתוח/להשמיע כל הודעה."""
    if not rec_url:
        return
    _executor.submit(_transcribe_manager_message, msg_id, rec_url)


def _transcribe_manager_message(msg_id, rec_url):
    from app import app, db
    with app.app_context():
        from models import ManagerMessage
        msg = ManagerMessage.query.get(msg_id)
        if not msg:
            return
        try:
            text, _duration, _is_video = _gemini_from_url(rec_url, language='he', output_language='he')
        except Exception as e:
            log.error(f"transcribe manager message {msg_id} failed: {e}")
            return
        msg.transcript = text or '(לא זוהה טקסט בהקלטה)'
        db.session.commit()


def _process(call_id, rec_url, customer_id, delivery_method, delivered_to, duration_seconds, transcription_tier='basic', language='he', output_language='he'):
    from app import app, db
    from models import Recording, Customer, Transaction
    from services.job_tracker import tracked
    with app.app_context(), tracked('call', label=f'שיחה {call_id}'):
        try:
            rec = Recording.query.filter_by(call_id=call_id).first()
            if rec:
                rec.status = 'transcribing'
                rec.progress = 3
                rec.rec_url = rec_url
                db.session.commit()

            db.session.remove()

            # --- הקלטת טעות: הקלטה מהטלפון (ימות) שקצרה מ-6 שניות לא נשלחת לתמלול ---
            # בלי חיוב ובלי שליחה ללקוח; בפרופיל הלקוח מופיע "הקלטת טעות".
            if _is_phone_recording_url(rec_url):
                from services import audio_prep
                secs = audio_prep.probe_duration(rec_url)
                if secs is not None and secs < MIN_PHONE_RECORDING_SECONDS:
                    rec = Recording.query.filter_by(call_id=call_id).first()
                    if rec:
                        rec.status = 'too_short'
                        rec.cost = 0.0
                        rec.duration_seconds = int(secs)
                        db.session.commit()
                    log.info(f"{call_id}: הקלטת טעות ({secs:.1f} שניות) - לא נשלחת לתמלול, בלי חיוב")
                    return

            tier = transcription_tier

            # טבלת אקסל מהקלטה - עיבוד נפרד (services/excel_tables.py)
            if tier == 'excel':
                from services.excel_tables import process_excel_recording
                process_excel_recording(call_id, rec_url, customer_id, delivery_method, delivered_to, duration_seconds)
                return

            if tier == 'premium':
                log.info(f"Using AlefBot for customer {customer_id}")

                # --- בדיקת יתרה מקדימה - לפני שליחה לאלף בוט (שעולה כסף!) ---
                from services import pricing as P
                customer_pre = Customer.query.get(customer_id)
                price_per_20min_premium_pre = P.unit_price(customer_pre, 'premium')   # מחיר ליחידה (20 או 5 דק')
                if duration_seconds and duration_seconds > 0:
                    cost_pre = P.cost_for(customer_pre, duration_seconds, 'premium')
                    if customer_pre and customer_pre.balance < cost_pre:
                        log.info(f"AlefBot pre-check: יתרה לא מספיקה עבור customer {customer_id} (צריך {cost_pre}, יש {customer_pre.balance})")
                        db.session.remove()
                        rec = Recording.query.filter_by(call_id=call_id).first()
                        if rec:
                            _save_pending_payment(
                                rec=rec,
                                customer=customer_pre,
                                duration_seconds=duration_seconds,
                                price_per_20min=price_per_20min_premium_pre,
                                delivery_method=delivery_method,
                                delivered_to=delivered_to,
                                transcription_tier=transcription_tier,
                                language=language,
                                output_language=output_language,
                            )
                        return

                alefbot_tier = 'standard'  # תמיד standard (היה premium_quality - פי 2 מחיר)
                # שפת פלט: 'he' = תרגם לעברית, 'original' (או כל ערך אחר) = השאר בשפת ההקלטה
                translate_heb = (output_language == 'he')
                job_id, actual_duration = _alefbot_submit(rec_url, call_id, model_tier=alefbot_tier, translate_to_hebrew=translate_heb)

                if job_id == ALEF_NO_SPEECH:
                    _finish_no_speech(call_id, customer_id, delivery_method, delivered_to, actual_duration)
                    return

                if job_id:
                    _ALEF_RETRY.pop(call_id, None)
                    db.session.remove()
                    rec = Recording.query.filter_by(call_id=call_id).first()
                    if rec:
                        rec.alefbot_job_id = job_id
                        rec.status = 'alefbot_pending'
                        if actual_duration:
                            rec.duration_seconds = actual_duration
                        db.session.commit()
                    log.info(f"AlefBot job submitted: {job_id}, waiting for webhook + polling backup")

                    # Polling כגיבוי — אם webhook לא הגיע, השרת ישאל בעצמו
                    import threading
                    def _poll_alefbot(job_id, call_id, customer_id, delivery_method, delivered_to):
                        import requests as req_poll, os as _os
                        api_key = _os.environ.get('ALEFBOT_API_KEY')
                        base = 'https://alef-bot.top/api/v1'
                        from app import app, db
                        with app.app_context():
                            # בדוק כל 30 שניות עד 30 דקות
                            for attempt in range(60):
                                time.sleep(30)
                                try:
                                    # בדוק אם כבר טופל ע"י webhook
                                    from models import Recording
                                    rec_check = Recording.query.filter_by(call_id=call_id).first()
                                    if rec_check and rec_check.status not in ('alefbot_pending',):
                                        log.info(f"AlefBot poll: job {job_id} already handled (status={rec_check.status}), stopping poll")
                                        return

                                    status_res = req_poll.get(
                                        f'{base}/transcriptions/{job_id}',
                                        headers={'Authorization': f'Bearer {api_key}'},
                                        timeout=15
                                    )
                                    job_status = status_res.json().get('status', '')
                                    log.info(f"AlefBot poll {attempt+1}/60: job={job_id} status={job_status}")

                                    if job_status == 'completed':
                                        art = req_poll.get(
                                            f'{base}/transcriptions/{job_id}/artifact?format=txt',
                                            headers={'Authorization': f'Bearer {api_key}'},
                                            timeout=30
                                        )
                                        art.raise_for_status()
                                        transcript = art.text.strip()
                                        log.info(f"AlefBot poll: transcript fetched {len(transcript)} chars")
                                        finalize_alefbot_recording(call_id, transcript)
                                        return
                                    elif job_status in ('failed', 'cancelled'):
                                        log.error(f"AlefBot poll: job {job_id} failed with status {job_status}")
                                        from models import Recording
                                        from services.recording_alerts import notify_recording_error
                                        notify_recording_error(call_id, f'אלף-בוט החזיר סטטוס "{job_status}" לתמלול (job {job_id})')
                                        return
                                except Exception as poll_err:
                                    log.warning(f"AlefBot poll error attempt {attempt+1}: {poll_err}")

                            log.error(f"AlefBot poll: job {job_id} timed out after 30 minutes")
                            try:
                                from services.recording_alerts import notify_recording_error
                                from models import Recording as _Rec
                                rec_to = _Rec.query.filter_by(call_id=call_id).first()
                                if rec_to and rec_to.status == 'alefbot_pending':
                                    notify_recording_error(call_id, f'אלף-בוט לא סיים את התמלול תוך 30 דקות (job {job_id}). '
                                                                    'ייתכן שעוד יגיע - אם לא, אפשר לשלוח שוב', mark_error=False)
                            except Exception:
                                pass

                    t = threading.Thread(
                        target=_poll_alefbot,
                        args=(job_id, call_id, customer_id, delivery_method, delivered_to),
                        daemon=True
                    )
                    t.start()
                    return
                else:
                    db.session.remove()
                    # השרת של אלף בוט לא זמין - ניסיון נוסף אחרי 10 / 20 / 30 דקות, ורק אחר כך התראה למנהל
                    n = _ALEF_RETRY.get(call_id, 0)
                    if n < 3:
                        _ALEF_RETRY[call_id] = n + 1
                        delay = 600 * (n + 1)
                        rec = Recording.query.filter_by(call_id=call_id).first()
                        if rec:
                            rec.status = 'queued'
                            db.session.commit()
                        log.warning(f"AlefBot לא זמין - ניסיון חוזר {n + 1}/3 בעוד {delay // 60} דקות ({call_id})")
                        import threading as _th
                        _th.Timer(delay, transcribe_async, args=(call_id, rec_url, customer_id, delivery_method, delivered_to,
                                                                  duration_seconds, transcription_tier, language, output_language)).start()
                        return
                    _ALEF_RETRY.pop(call_id, None)
                    from services.recording_alerts import notify_recording_error
                    notify_recording_error(call_id, 'השליחה לתמלול מקצועי (אלף-בוט) נכשלה גם אחרי ניסיונות חוזרים במשך כשעה '
                                                    '(השרת שלהם לא זמין) - פרטים בלוג תחת "AlefBot submit error". '
                                                    'אפשר להפעיל "תמלול חוזר" מכרטיס ההקלטה.')
                    return

            else:
                # gemini או כל ברירת מחדל
                log.info(f"Using Gemini for customer {customer_id}")

                # אומדן אורך לפי גודל קובץ אם לא ידוע
                if not duration_seconds or duration_seconds == 0:
                    try:
                        head_r = requests.head(rec_url, timeout=10, allow_redirects=True)
                        content_length = int(head_r.headers.get('Content-Length', 0))
                        if content_length > 0:
                            # WAV 16kHz mono 16bit: ~32KB לשנייה, אודיו דחוס: ~1KB לשנייה
                            url_lower = rec_url.lower()
                            if 'wav' in url_lower or content_length > 10_000_000:
                                duration_seconds = content_length // 32000
                            else:
                                duration_seconds = content_length // 1000
                            log.info(f"Estimated duration from Content-Length {content_length}: {duration_seconds}s")
                    except Exception as e:
                        log.warning(f"Could not estimate duration: {e}")

                # בדיקת יתרה לפי אומדן אורך לפני תמלול
                if duration_seconds and duration_seconds > 0:
                    from services import pricing as P
                    customer_pre = Customer.query.get(customer_id)
                    price_per_20min_pre = P.unit_price(customer_pre, 'basic')   # מחיר ליחידה (20 או 5 דק')
                    _rec_pre = Recording.query.filter_by(call_id=call_id).first()
                    # מבצע דקות חינם: חלק מהאורך (או כולו) לא מחויב
                    cost_pre = P.basic_cost_with_promo(customer_pre, duration_seconds,
                                                       _rec_pre.id if _rec_pre else None)[0]
                    if customer_pre and customer_pre.balance < cost_pre:
                        log.info(f"Insufficient balance for {call_id}: need {cost_pre}, have {customer_pre.balance}")
                        db.session.remove()
                        rec = Recording.query.filter_by(call_id=call_id).first()
                        if rec:
                            _save_pending_payment(
                                rec=rec,
                                customer=customer_pre,
                                duration_seconds=duration_seconds,
                                price_per_20min=price_per_20min_pre,
                                delivery_method=delivery_method,
                                delivered_to=delivered_to,
                                transcription_tier=transcription_tier,
                                language=language,
                                output_language=output_language,
                            )
                        return

                _progress_local.call_id = call_id
                # זיהוי דוברים - בכל תמלול (מתג speakers_always_on) או כשביקש סיכום AI. ללקוח - תמלול נקי
                _spk_out, _spk_tok, _spk_tok2 = None, None, None
                try:
                    from services import ai_summary as _AS
                    from services import transcribe_v2 as _TV2
                    _r = Recording.query.filter_by(call_id=call_id).first()
                    if _r is not None and (_AS.speakers_always() or
                                          (_r.want_summary and _AS.enabled_for(Customer.query.get(customer_id)))):
                        _spk_out = []
                        _spk_tok = _TV2.speakers_on.set(True)
                        _spk_tok2 = _TV2.speakers_out.set(_spk_out)
                except Exception:
                    log.exception('speakers flag')
                try:
                    from services import transcribe_v3 as _TV3
                    with _TV3.ctx_for_ids(customer_id=customer_id):
                        transcript_raw, actual_duration, is_video = _gemini_from_url(rec_url, language, output_language)
                finally:
                    _progress_local.call_id = None
                    if _spk_tok is not None:
                        _TV2.speakers_on.reset(_spk_tok)
                        _TV2.speakers_out.reset(_spk_tok2)
                speakers_text = _spk_out[0] if _spk_out else None
                transcript_fixed = transcript_raw
                price_key = 'price_per_20min_video' if is_video else 'price_per_20min_basic'
                description_tier = 'וידאו' if is_video else 'רגיל'

            if actual_duration and actual_duration > 0:
                duration_seconds = actual_duration
                log.info(f"Actual duration from file: {duration_seconds}s")

            # סגור ופתח מחדש את ה-connection — חיוני לתמלולים ארוכים שה-SSL נסגר
            for _attempt in range(5):
                try:
                    db.session.remove()
                    db.engine.dispose()
                    break
                except Exception as _e:
                    log.warning(f"DB dispose attempt {_attempt+1} failed: {_e}")
                    time.sleep(2)

            rec = None
            for _attempt in range(5):
                try:
                    rec = Recording.query.filter_by(call_id=call_id).first()
                    break
                except Exception as _e:
                    log.warning(f"DB query attempt {_attempt+1} failed: {_e}")
                    db.session.remove()
                    db.engine.dispose()
                    time.sleep(3)

            if not transcript_raw:
                from services.recording_alerts import notify_recording_error
                notify_recording_error(call_id, 'התמלול (רגיל) לא החזיר טקסט - הקובץ לא ירד, לא בפורמט מוכר, או ש-Gemini נכשל. פרטים בלוג תחת "Gemini"')
                return

            from services import pricing as P
            customer = Customer.query.get(customer_id)
            kind = 'video' if price_key == 'price_per_20min_video' else 'basic'
            price_per_20min = P.unit_price(customer, kind)          # מחיר ליחידה (20 או 5 דק')
            promo_free = 0
            if kind == 'basic' and not (rec and rec.promo_declined):   # מבצע: דקות חינם (אלא אם בחר בשיחה לא לממש)
                cost, promo_free = P.basic_cost_with_promo(customer, duration_seconds, rec.id if rec else None)
            else:
                cost = P.cost_for(customer, duration_seconds, kind)
            promo_fax = P.promo_fax_fee(customer, duration_seconds, delivery_method, promo_free)
            fax_extra = P.fax_surcharge(customer, duration_seconds, delivery_method) + promo_fax

            # בדיקה סופית שהיתרה מספיקה (לאחר שיודעים את האורך המדויק)
            if customer and customer.balance < cost + fax_extra:
                log.info(f"Insufficient balance after transcription for {call_id}: need {cost}, have {customer.balance}")
                rec = Recording.query.filter_by(call_id=call_id).first()
                if rec:
                    _save_pending_payment(
                        rec=rec,
                        customer=customer,
                        duration_seconds=duration_seconds,
                        price_per_20min=price_per_20min,
                        delivery_method=delivery_method,
                        delivered_to=delivered_to,
                        transcription_tier=transcription_tier,
                        language=language,
                        output_language=output_language,
                        transcript=transcript_fixed,  # שמור טרנסקריפט — לא לתמלל שוב
                    )
                return

            if rec:
                rec.transcript = transcript_fixed
                if speakers_text:
                    rec.transcript_speakers = speakers_text
                rec.summary = ''
                rec.status = 'transcribed'
                rec.cost = cost
                rec.duration_seconds = duration_seconds
                rec.promo_free_seconds = promo_free or None
                db.session.commit()

            if customer:
                customer.balance -= cost
                promo_note = ''
                if promo_free:
                    promo_note = ' - הקלטה ראשונה היום, חינם במבצע' if not cost else ' - הקלטה ראשונה היום, חלקית חינם במבצע'
                txn = Transaction(
                    customer_id=customer_id,
                    amount=-cost,
                    type='debit',
                    description=f'תמלול {duration_seconds//60} דקות ({description_tier}{", לפי 5 דק׳" if P.unit_minutes(customer) == 5 else ""}){promo_note}',
                    recording_id=rec.id if rec else None
                )
                db.session.add(txn)
                if promo_fax:
                    customer.balance -= promo_fax
                    db.session.add(Transaction(customer_id=customer_id, amount=-promo_fax, type='debit',
                                               recording_id=rec.id if rec else None,
                                               description='שליחת פקס (תמלול חינם במבצע)'))
                db.session.commit()
                P.charge_fax_surcharge(customer, rec.id if rec else None, duration_seconds, delivery_method)

            from services import ai_summary as AS
            summary, summary_note = AS.for_delivery(rec, customer)
            if delivery_method == 'email':
                source_filename = rec.source_filename if rec else None
                from routes.recording_proxy import recording_download_url
                download_url = recording_download_url(rec.id) if rec else ''
                _send_email(delivered_to, AS.delivery_transcript(rec, transcript_fixed, summary), customer, download_url,
                            duration_seconds, source_filename=source_filename, summary=summary, summary_note=summary_note)
            elif delivery_method == 'fax':
                _send_fax(delivered_to, AS.plain_for_fax(summary) + AS.delivery_transcript(rec, transcript_fixed, summary),
                          customer, duration_seconds, call_id)

            if rec:
                rec.status = 'delivered'
                db.session.commit()

        except Exception as e:
            log.error(f"Error processing {call_id}: {e}", exc_info=True)
            # בעבר ההקלטה נשארה "transcribing" לנצח; עכשיו מסומנת שגיאה (אם עוד לא חויבה) + התראה
            try:
                db.session.rollback()
            except Exception:
                pass
            from services.recording_alerts import notify_recording_error
            notify_recording_error(call_id, f'תקלה בעיבוד: {type(e).__name__}: {e}')


_EMAIL_FILE_BACKUP_LIMIT = 150 * 1024 * 1024   # קובץ גדול מזה לא נכנס ל-DB (זיכרון)


def _email_file_path(rec_url):
    """נתיב הקובץ בדיסק להקלטה שהגיעה במייל (rec_url של /api/recordings-email/...), או None."""
    import os
    if '/api/recordings-email/' not in (rec_url or ''):
        return None
    from routes.email_inbound import RECORDINGS_EMAIL_DIR
    filename = os.path.basename((rec_url or '').rsplit('/', 1)[-1])
    return os.path.join(RECORDINGS_EMAIL_DIR, filename) if filename else None


def backup_email_file(rec):
    """מגבה ב-DB (file_data) את קובץ המייל של הקלטה - הדיסק של השרת נמחק בכל דפלוי."""
    import os
    path = _email_file_path(rec.rec_url)
    if not path or rec.file_data or not os.path.exists(path):
        return
    if os.path.getsize(path) > _EMAIL_FILE_BACKUP_LIMIT:
        log.warning(f"{rec.call_id}: קובץ המייל גדול מ-150MB - לא מגובה ב-DB")
        return
    try:
        with open(path, 'rb') as f:
            rec.file_data = f.read()
    except OSError as e:
        log.error(f"{rec.call_id}: גיבוי קובץ המייל נכשל: {e}")


def restore_email_file(rec_url, file_data, call_id=''):
    """מחזיר לדיסק קובץ מייל מגובה (אם נמחק), לאותו נתיב שה-rec_url מצביע אליו."""
    import os
    path = _email_file_path(rec_url)
    if not path or not file_data or os.path.exists(path):
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(file_data)
        log.info(f"{call_id}: קובץ המייל שוחזר מהגיבוי ב-DB ל-{path}")
    except OSError as e:
        log.error(f"{call_id}: שחזור קובץ המייל נכשל: {e}")


def _get_pending_recordings(customer_id):
    """מחזיר הקלטות ממתינות לתשלום שטרם פגה תקופתן"""
    from models import Recording
    from datetime import datetime
    return Recording.query.filter_by(
        customer_id=customer_id,
        status='pending_payment'
    ).filter(
        Recording.expires_at > datetime.utcnow()
    ).order_by(Recording.created_at.asc(), Recording.id.asc()).all()   # לפי סדר הקבלה


def process_pending_recordings(customer_id):
    """נקרא אחרי טעינת ארנק - מתמלל הקלטות ממתינות אם יש יתרה מספקת"""
    from app import app, db
    from models import Recording, Customer
    from datetime import datetime
    from services.job_tracker import tracked

    with app.app_context(), tracked('call', label=f'תור ממתין - לקוח {customer_id}'):
        customer = Customer.query.get(customer_id)
        if not customer:
            return

        pending = _get_pending_recordings(customer_id)
        if not pending:
            log.info(f"process_pending_recordings: no pending for customer {customer_id}")
            return

        for rec in pending:
            from services import pricing as P
            db.session.refresh(customer)
            kind = P.kind_for_tier(rec.transcription_tier)
            promo_free = 0
            if kind == 'basic' and rec.transcript and not rec.promo_declined:
                cost, promo_free = P.basic_cost_with_promo(customer, rec.duration_seconds or 0, rec.id)
            else:
                cost = P.cost_for(customer, rec.duration_seconds or 0, kind)
            promo_fax = P.promo_fax_fee(customer, rec.duration_seconds or 0, rec.delivery_method, promo_free)
            fax_extra = P.fax_surcharge(customer, rec.duration_seconds or 0, rec.delivery_method) + promo_fax
            if customer.balance < cost + fax_extra:
                log.info(f"process_pending_recordings: not enough balance for rec {rec.id} (need {cost}, have {customer.balance})")
                continue

            log.info(f"process_pending_recordings: processing rec {rec.id} for customer {customer_id}")

            # הקלטה עם עריכה - קובץ ה-Word המוכן נשמר ב-excel_file: מחייבים ושולחים אותו
            if rec.transcription_tier == 'phone_edit' and rec.excel_file:
                from models import Transaction
                from services import phone_edit as PE
                customer.balance -= cost
                db.session.add(Transaction(customer_id=customer_id, amount=-cost, type='debit', recording_id=rec.id,
                                           description=f'הקלטה עם עריכה {max(1, round((rec.duration_seconds or 0) / 60))} דקות'))
                rec.status = 'transcribed'
                rec.cost = cost
                db.session.commit()
                P.charge_fax_surcharge(customer, rec.id, rec.duration_seconds or 0, rec.delivery_method)
                try:
                    PE.deliver(rec, customer, rec.excel_file, rec.transcript or '')
                except Exception as e:
                    log.error(f"process_pending_recordings: שליחת הקלטה עם עריכה {rec.call_id} נכשלה: {e}")
                    from services.recording_alerts import notify_recording_error
                    notify_recording_error(rec.call_id, f'הקלטה עם עריכה (אחרי טעינה): {e}')
                continue

            # אם יש כבר טרנסקריפט שמור — לא לתמלל שוב, רק לחייב ולשלוח
            # (טבלת אקסל תמיד עוברת עיבוד מלא - היא לא נשמרת כטקסט בהמתנה)
            if rec.transcript and rec.transcription_tier != 'excel':
                log.info(f"process_pending_recordings: transcript already exists, charging and sending")
                customer.balance -= cost
                from models import Transaction
                txn = Transaction(
                    customer_id=customer_id,
                    amount=-cost,
                    type='debit',
                    description=f'תמלול {(rec.duration_seconds or 0)//60} דקות' + (' (הקלטה ראשונה היום - מבצע)' if promo_free else ''),
                    recording_id=rec.id
                )
                db.session.add(txn)
                if promo_fax:
                    customer.balance -= promo_fax
                    db.session.add(Transaction(customer_id=customer_id, amount=-promo_fax, type='debit', recording_id=rec.id,
                                               description='שליחת פקס (תמלול חינם במבצע)'))
                rec.status = 'transcribed'
                rec.cost = cost
                rec.promo_free_seconds = promo_free or None
                db.session.commit()
                P.charge_fax_surcharge(customer, rec.id, rec.duration_seconds or 0, rec.delivery_method)

                # שלח למייל/פקס
                from services.transcribe import _send_email, _send_fax
                from services import ai_summary as AS
                summary, summary_note = AS.for_delivery(rec, customer)
                if rec.delivery_method == 'email' and rec.delivered_to:
                    from routes.recording_proxy import recording_download_url
                    _send_email(rec.delivered_to, AS.delivery_transcript(rec, rec.transcript, summary), customer, recording_download_url(rec.id), rec.duration_seconds or 0, is_premium=(rec.transcription_tier == 'premium'),
                                summary=summary, summary_note=summary_note)
                elif rec.delivery_method == 'fax' and rec.delivered_to:
                    _send_fax(rec.delivered_to, AS.plain_for_fax(summary) + AS.delivery_transcript(rec, rec.transcript, summary), customer, rec.duration_seconds or 0, rec.call_id)
                rec.status = 'delivered'          # בלי זה ההקלטה נשארה "שולחת ללקוח" והתריעה כתקועה
                db.session.commit()
                continue

            # אין טרנסקריפט — תמלל מחדש (קובץ מייל - קודם משחזרים מהגיבוי אם נמחק בדפלוי)
            restore_email_file(rec.rec_url, rec.file_data, rec.call_id)
            rec.file_data = None
            rec.status = 'queued'
            db.session.commit()

            transcribe_async(
                call_id=rec.call_id,
                rec_url=rec.rec_url,
                customer_id=customer_id,
                delivery_method=rec.delivery_method,
                delivered_to=rec.delivered_to,
                duration_seconds=rec.duration_seconds or 0,
                transcription_tier=rec.transcription_tier or 'gemini',
                language=rec.language or 'he',
                output_language=rec.output_language or 'he',
            )


def resume_queued_recordings():
    """נקרא כשמכבים את "מצב תחזוקה" (/admin/maintenance) - מוצא את כל
    השיחות שנקלטו בזמן שהמצב היה דלוק (status='queued_maintenance', ראה
    routes/api.py /api/transcribe וגם routes/email_inbound.py) ומעביר אותן
    לעיבוד רגיל, בדיוק כאילו הן הגיעו עכשיו. כל מה שצריך כבר נשמר על השורה
    עצמה ב-DB (rec_url וכו') - לא תלוי בשום דבר שנשאר רק בזיכרון. מחזיר
    כמה שיחות שוחררו."""
    from app import app, db
    from models import Recording

    with app.app_context():
        # מיילים לאנשי קשר משוחררים בנפרד (services/customer_mail.resume_queued) - לא כתמלול רגיל
        queued = (Recording.query.filter_by(status='queued_maintenance')
                  .filter(db.or_(Recording.transcription_tier.is_(None),
                                 Recording.transcription_tier.notin_(('email_out', 'task')))).all())
        if not queued:
            return 0
        released = []
        for rec in queued:
            rec.status = 'processing'
            released.append({
                'call_id': rec.call_id, 'rec_url': rec.rec_url, 'customer_id': rec.customer_id,
                'delivery_method': rec.delivery_method, 'delivered_to': rec.delivered_to,
                'duration_seconds': rec.duration_seconds or 0,
                'transcription_tier': rec.transcription_tier or 'basic',
                'language': rec.language or 'he', 'output_language': rec.output_language or 'he',
                'file_data': rec.file_data,
            })
            # ה-DB backup כבר לא נחוץ אחרי ששוחררה - מנקים כדי לא לנפח את
            # הטבלה סתם (ה-restore בפועל קורה למטה, לפני קריאת transcribe_async)
            rec.file_data = None
        db.session.commit()

    for r in released:
        # הקלטת אימייל ששוהתה נשמרה בגיבוי ב-DB (file_data) - משחזרים לדיסק אם נמחק בדפלוי
        restore_email_file(r['rec_url'], r.get('file_data'), r['call_id'])

        transcribe_async(
            r['call_id'], r['rec_url'], r['customer_id'], r['delivery_method'], r['delivered_to'],
            r['duration_seconds'], r['transcription_tier'], r['language'], r['output_language'],
        )
    log.info(f"resume_queued_recordings: released {len(released)} calls queued during maintenance mode")
    return len(released)


def _save_pending_payment(rec, customer, duration_seconds, price_per_20min,
                           delivery_method, delivered_to, transcription_tier,
                           language, output_language, transcript=None):
    """שומר הקלטה במצב pending_payment ושולח מייל ללקוח"""
    from datetime import datetime, timedelta

    from services import pricing as P
    units = P.units_for(customer, duration_seconds)            # price_per_20min = מחיר ליחידה של הלקוח
    cost = round(units * price_per_20min, 2) + P.fax_surcharge(customer, duration_seconds, delivery_method)
    if P.kind_for_tier(transcription_tier) == 'basic' and not rec.promo_declined:   # מבצע: רק החלק שמעבר לדקות החינם
        cost = round(P.basic_cost_with_promo(customer, duration_seconds, rec.id)[0]
                     + P.fax_surcharge(customer, duration_seconds, delivery_method), 2)

    rec.status = 'pending_payment'
    rec.duration_seconds = duration_seconds
    rec.delivery_method = delivery_method
    rec.delivered_to = delivered_to
    rec.transcription_tier = transcription_tier
    rec.language = language
    rec.output_language = output_language
    rec.expires_at = datetime.utcnow() + timedelta(hours=72)
    # שמור טרנסקריפט אם כבר תומלל — כדי לא לתמלל שוב
    if transcript:
        rec.transcript = transcript
    else:
        backup_email_file(rec)   # עד הטעינה יכול לעבור דפלוי שמוחק את הקובץ מהדיסק

    from app import db
    db.session.commit()

    log.info(f"Recording {rec.call_id} saved as pending_payment, expires {rec.expires_at}, cost={cost}")

    if customer and customer.email:
        try:
            _send_insufficient_balance_email(customer.email, duration_seconds, cost, customer.balance)
        except Exception as e:
            log.error(f"Failed to send insufficient balance email: {e}")


def _send_insufficient_balance_email(to_email, duration_seconds, cost, balance):
    """שולח מייל ללקוח שהיתרה אינה מספיקה"""
    if _is_system_inbound_address(to_email):
        log.error(f"חסימת שליחת מייל יתרה לכתובת המערכת עצמה ({to_email}) - מניעת לולאה")
        return

    import sendgrid
    from sendgrid.helpers.mail import Mail, Email

    from services import email_templates as ET
    subject, html = ET.mail('transcript_no_balance', {'דקות': duration_seconds // 60, 'יתרה': ET.money(balance),
                                                      'עלות': ET.money(cost)})

    sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
    message = Mail(
        from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
        to_emails=to_email,
        subject=subject,
        html_content=html,
    )
    sg.send(message)
    log.info(f"Insufficient balance email sent to {to_email}")


# הנחיית אוצר מילים לאלף בוט (user_prompt) - כמו בפרומפט של Gemini בתמלול הרגיל
ALEFBOT_USER_PROMPT = ('תוכן תורני: פסוקים, משנה, גמרא, ארמית, ראשי תיבות ושמות רבנים וספרים - בכתיב הנכון. '
                       'הדובר עשוי לדבר או לצטט בהגייה אשכנזית-חסידית (למשל "בוריך אתוה", "תוירה", "שבס") - '
                       'יש לכתוב לפי הכתיב העברי התקני ("ברוך אתה", "תורה", "שבת") ולא לפי ההגייה. '
                       'שמות אנשים ומקומות בדיוק כפי שנאמרו.')


def alefbot_fetch_credits(job_id):
    """כמה קרדיטים אלף בוט חייבו על תמלול (GET /transcriptions/<job>, credits_used). None אם לא ידוע."""
    import requests
    try:
        r = requests.get(f'https://alef-bot.top/api/v1/transcriptions/{job_id}',
                         headers={'Authorization': f'Bearer {os.environ.get("ALEFBOT_API_KEY", "")}'}, timeout=30)
        r.raise_for_status()
        data = r.json()
        v = data.get('credits_used')
        if v is None:
            log.info(f'AlefBot credits for {job_id}: עדיין לא ידוע (status={data.get("status")})')
        return float(v) if v is not None else None
    except Exception as e:
        log.warning(f'AlefBot credits for {job_id}: {e}')
        return None


def save_alefbot_credits_async(call_id):
    """ברקע: שומר על ההקלטה כמה קרדיטים אלף בוט חייבו (נקרא בסיום כל תמלול מקצועי - גם
    כשהתוצאה הגיעה ב-webhook וגם כשנמשכה בבדיקה התקופתית). מנסה עד 5 פעמים, כל 20 שניות."""
    import threading

    def work():
        from app import app, db
        from models import Recording
        with app.app_context():
            rec = Recording.query.filter_by(call_id=call_id).first()
            job_id = rec.alefbot_job_id if rec else None
            if not job_id:
                return
            for attempt in range(5):
                credits = alefbot_fetch_credits(job_id)
                if credits is not None:
                    rec = Recording.query.filter_by(call_id=call_id).first()
                    rec.alefbot_credits = credits
                    db.session.commit()
                    log.info(f'AlefBot job {job_id}: {credits} קרדיטים נשמרו')
                    return
                time.sleep(20)
            log.warning(f'AlefBot job {job_id}: לא התקבל credits_used אחרי 5 ניסיונות')
    threading.Thread(target=work, daemon=True).start()


def _alefbot_submit(rec_url, call_id, model_tier='standard', translate_to_hebrew=False):
    """שליחה לאלף בוט עם ניסיונות חוזרים מהירים: אם השרת שלהם נפל לרגע (502/503/504, ניתוק,
    זמן תגובה) - מנסים שוב אחרי 10 ואחרי 30 שניות."""
    job_id, dur = None, 0
    for attempt, wait in enumerate((0, 10, 30), 1):
        if wait:
            log.warning(f"AlefBot: ניסיון חוזר {attempt}/3 בעוד {wait} שניות ({call_id})")
            time.sleep(wait)
        job_id, dur, transient = _alefbot_submit_once(rec_url, call_id, model_tier, translate_to_hebrew)
        if job_id or not transient:
            break
    return job_id, dur


def _alefbot_submit_once(rec_url, call_id, model_tier='standard', translate_to_hebrew=False):
    """שולח ל-AlefBot ומחזיר (job_id, משך, האם השגיאה זמנית).
    הקובץ לא נטען לזיכרון: נקרא מהדיסק (או מורד בזרימה), מומר ל-16kHz מונו
    בחלקים (services/audio_prep.py), ומועלה ישירות מהקובץ. כך גם הקלטה של
    1-2GB לא מפילה את השרת."""
    from services import audio_prep
    src = prepared = None
    try:
        api_key = os.environ.get('ALEFBOT_API_KEY')
        base_url = 'https://alef-bot.top/api/v1'
        webhook_url = os.environ.get('APP_BASE_URL', '').rstrip('/') + '/api/alefbot-webhook'

        src = audio_prep.open_source(rec_url)
        prepared = audio_prep.prepare_wav(src[0], replace_original=not src[1])
        if prepared:
            upload_path, actual_duration = prepared[0], prepared[2]
        else:
            # פורמט שלא הצלחנו להמיר - שולחים את המקור כמו שהוא (כמו פעם)
            upload_path, actual_duration = src[0], 0
            log.warning(f"AlefBot: לא הומר, נשלח המקור כמו שהוא ({os.path.getsize(upload_path)} bytes)")
        # זיהוי דיבור (services/vad.py), כמו בתמלול הרגיל: לאלף בוט נשלח רק הדיבור. הקלטה של כמה דקות
        # בלי דיבור (מחכים על הקו / צלצולים / אין מענה) קיבלה ממנו טקסט שלא נאמר ("הזיות", תלונה מ-13.12.2026).
        # הלקוח מחויב לפי האורך המקורי, ובקובץ שנשמר / נשלח להורדה לא נוגעים.
        if prepared:
            from services import vad as VAD
            _plan = VAD.plan_for(upload_path, 10 ** 9)
            if _plan:
                _p, _speech, _total = _plan
                if _speech < NO_SPEECH_SECONDS:
                    log.warning(f"AlefBot: אין דיבור בהקלטה ({_speech:.1f}s מתוך {_total:.0f}s) - לא נשלח ({call_id})")
                    return ALEF_NO_SPEECH, actual_duration or int(_total), False
                if _speech < _total * 0.9:
                    segs = [seg for ch in _p for seg in ch]
                    speech_path = upload_path + '.speech.wav'
                    VAD.write_speech_wav(upload_path, segs, speech_path)
                    try:
                        os.remove(upload_path)
                    except OSError:
                        pass
                    os.replace(speech_path, upload_path)
                    log.info(f"AlefBot: נשלח רק הדיבור - {_speech:.0f}s מתוך {_total:.0f}s ({call_id})")
        size_bytes = os.path.getsize(upload_path)
        log.info(f"AlefBot: מוכן להעלאה {size_bytes} bytes, Duration: {actual_duration}s")

        # שלב 1 — צור upload slot
        upload_res = requests.post(
            f'{base_url}/uploads',
            headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
            json={'filename': f'{call_id}.wav', 'content_type': 'audio/wav', 'size_bytes': size_bytes},
            timeout=30
        )
        upload_res.raise_for_status()
        upload_id = upload_res.json().get('upload_id')
        log.info(f"AlefBot upload slot created: {upload_id}")

        # שלב 2 — העלה את הקובץ, בזרימה מהדיסק
        with open(upload_path, 'rb') as fh:
            put_res = requests.put(
                f'{base_url}/uploads/{upload_id}/binary',
                headers={'Authorization': f'Bearer {api_key}', 'Content-Length': str(size_bytes)},
                data=fh,
                timeout=(30, 600)
            )
        put_res.raise_for_status()
        log.info(f"AlefBot file uploaded")

        # שלב 3 — צור תמלול עם webhook
        transcribe_res = requests.post(
            f'{base_url}/transcriptions',
            headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
            json={
                'upload_id': upload_id,
                'output_format': 'plain_text',
                'webhook_url': webhook_url,
                'model_tier': model_tier,
                'translate_to_hebrew': translate_to_hebrew,
                'user_prompt': ALEFBOT_USER_PROMPT,
            },
            timeout=30
        )
        if not transcribe_res.ok:
            log.error(f"AlefBot transcription error {transcribe_res.status_code}: {transcribe_res.text}")
        transcribe_res.raise_for_status()
        job_id = transcribe_res.json().get('job_id') or transcribe_res.json().get('id')
        log.info(f"AlefBot job created: {job_id} for call {call_id}")
        return job_id, actual_duration, False

    except Exception as e:
        log.error(f"AlefBot submit error: {e}")
        code = getattr(getattr(e, 'response', None), 'status_code', None)
        transient = isinstance(e, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)) or \
            (code is not None and (code >= 500 or code == 429))
        return None, 0, transient
    finally:
        audio_prep.cleanup(prepared, src)


def _finish_no_speech(call_id, customer_id, delivery_method, delivered_to, duration):
    """תמלול מקצועי של הקלטה בלי דיבור: לא נשלח לאלף בוט (אין לו ממה להמציא טקסט), ומסתיים בדיוק
    כמו תמלול רגיל בלי דיבור - חיוב לפי האורך, וללקוח נשלח "לא נמצא דיבור בהקלטה"."""
    from app import db
    from models import Recording
    db.session.remove()
    rec = Recording.query.filter_by(call_id=call_id).first()
    if not rec:
        return
    if duration:
        rec.duration_seconds = duration
    rec.status = 'alefbot_pending'          # כדי שהסיום הרגיל של אלף בוט יתפוס אותה (חיוב + שליחה)
    rec.alefbot_job_id = None
    db.session.commit()
    log.info(f"AlefBot: {call_id} - אין דיבור, לא נשלח לאלף בוט; מסתיים כרגיל עם '{NO_SPEECH_TEXT}'")
    finalize_alefbot_recording(call_id, NO_SPEECH_TEXT)


def alefbot_transcribe_wait(rec_url, ref, translate_to_hebrew=True, max_minutes=45):
    """תמלול מקצועי (אלף בוט) לעבודות שאינן הקלטת לקוח (למשל העלאה של מוסד): שולח, ממתין לסיום
    בבדיקה כל 20 שניות, ומחזיר (טקסט, משך בשניות). כשל - (None, 0).
    (ה-webhook של אלף בוט לא ימצא הקלטה עם המזהה הזה - הוא פשוט יתעלם; התוצאה נאספת כאן.)"""
    job_id, duration = _alefbot_submit(rec_url, ref, model_tier='standard', translate_to_hebrew=translate_to_hebrew)
    if job_id == ALEF_NO_SPEECH:
        return NO_SPEECH_TEXT, duration
    if not job_id:
        return None, 0
    api_key = os.environ.get('ALEFBOT_API_KEY')
    base = 'https://alef-bot.top/api/v1'
    for attempt in range(max_minutes * 3):
        time.sleep(20)
        try:
            st = requests.get(f'{base}/transcriptions/{job_id}', headers={'Authorization': f'Bearer {api_key}'},
                              timeout=15).json().get('status', '')
            if st == 'completed':
                art = requests.get(f'{base}/transcriptions/{job_id}/artifact?format=txt',
                                   headers={'Authorization': f'Bearer {api_key}'}, timeout=30)
                art.raise_for_status()
                log.info(f"AlefBot ({ref}): הושלם, {len(art.text)} תווים")
                return art.text.strip(), duration
            if st in ('failed', 'cancelled'):
                log.error(f"AlefBot ({ref}): job {job_id} {st}")
                return None, 0
        except Exception as e:
            log.warning(f"AlefBot ({ref}) poll {attempt + 1}: {e}")
    log.error(f"AlefBot ({ref}): לא הסתיים תוך {max_minutes} דקות")
    return None, 0


def finalize_alefbot_recording(call_id, transcript_text):
    """נקרא מה-webhook כשאלף בוט מסיים (או מהבדיקה התקופתית)"""
    try:
        save_alefbot_credits_async(call_id)
    except Exception as e:
        log.warning(f'AlefBot credits: {e}')
    from app import app, db
    from models import Recording, Customer, Transaction

    with app.app_context():
        try:
            db.session.remove()
            rec = Recording.query.filter_by(call_id=call_id).first()
            if not rec:
                log.error(f"AlefBot webhook: recording not found for call {call_id}")
                return

            # --- נעילה אטומית: מונעת מה-webhook וה-polling לסיים את אותה הקלטה פעמיים ---
            # UPDATE עם WHERE על הסטטוס הנוכחי הוא פעולה אטומית ברמת בסיס הנתונים -
            # רק אחד מהשניים (webhook/polling) "יזכה" ויקבל rowcount=1, השני יקבל 0 ויעצור כאן.
            # זה חסין ל-race condition, בניגוד לבדיקת SELECT-ואז-UPDATE שהייתה קיימת קודם ב-polling בלבד.
            claim = db.session.execute(
                db.text("UPDATE recordings SET status = 'alefbot_finalizing' WHERE call_id = :call_id AND status = 'alefbot_pending'"),
                {'call_id': call_id}
            )
            db.session.commit()
            if claim.rowcount == 0:
                log.info(f"AlefBot finalize: {call_id} כבר טופל (webhook/polling) - מדלג כדי למנוע חיוב/מייל כפול")
                return

            duration_seconds = rec.duration_seconds or 0
            from services import pricing as P
            customer = Customer.query.get(rec.customer_id)
            price_per_20min = P.unit_price(customer, 'premium')     # מחיר ליחידה (20 או 5 דק')
            cost = P.cost_for(customer, duration_seconds, 'premium')
            fax_extra = P.fax_surcharge(customer, duration_seconds, rec.delivery_method)

            # --- בדיקת יתרה שהייתה חסרה לגמרי במסלול הזה - היה מחייב למינוס בלי בדיקה ---
            if customer and customer.balance < cost + fax_extra:
                log.info(f"AlefBot finalize: יתרה לא מספיקה עבור customer {rec.customer_id} (צריך {cost}, יש {customer.balance})")
                rec.alefbot_job_id = None  # מנקה כדי שלא יתפוס webhook חוזר מאלף בוט וישלח שוב את אותה הודעה
                _save_pending_payment(
                    rec, customer, duration_seconds, price_per_20min,
                    rec.delivery_method, rec.delivered_to, rec.transcription_tier,
                    rec.language, rec.output_language, transcript=transcript_text
                )
                return

            rec.transcript = transcript_text
            rec.summary = ''
            rec.status = 'transcribed'
            rec.cost = cost
            rec.alefbot_job_id = None
            db.session.commit()

            if customer:
                customer.balance -= cost
                txn = Transaction(
                    customer_id=rec.customer_id,
                    amount=-cost,
                    type='debit',
                    description=f'תמלול {duration_seconds//60} דקות (מקצועי{", לפי 5 דק׳" if P.unit_minutes(customer) == 5 else ""})',
                    recording_id=rec.id
                )
                db.session.add(txn)
                db.session.commit()
                P.charge_fax_surcharge(customer, rec.id, duration_seconds, rec.delivery_method)

            from services import ai_summary as AS
            summary, summary_note = AS.for_delivery(rec, customer)
            if rec.delivery_method == 'email':
                from routes.recording_proxy import recording_download_url
                _send_email(rec.delivered_to, transcript_text, customer, recording_download_url(rec.id), duration_seconds, source_filename=rec.source_filename, is_premium=True,
                            summary=summary, summary_note=summary_note)
            elif rec.delivery_method == 'fax':
                _send_fax(rec.delivered_to, AS.plain_for_fax(summary) + transcript_text, customer, duration_seconds, call_id)

            rec.status = 'delivered'
            db.session.commit()
            log.info(f"AlefBot recording {call_id} finalized and delivered")

        except Exception as e:
            log.error(f"AlefBot finalize error for {call_id}: {e}", exc_info=True)
            try:
                db.session.rollback()
            except Exception:
                pass
            from services.recording_alerts import notify_recording_error
            notify_recording_error(call_id, f'התמלול המקצועי חזר מאלף-בוט, אבל השליחה ללקוח נכשלה: {type(e).__name__}: {e}',
                                   mark_error=False)


_TS_RE = re.compile(r'(?<![\d:/.])\d{1,2}:\d{2}(?::\d{2})?(?![\d:])')
_PREAMBLE_RE = re.compile(r'^\W{0,3}[\u0600-\u06FF]*\s*(?:\S+\s+){0,2}(?:תמלול|transcri)\S*(?:\s+\S+){0,3}\s*:\s*$', re.I)


def clean_model_transcript(text, output_language='he'):
    """ניקוי "תוספות" של המודל לתמלול של חלק:
    - חותמות זמן (00:03, 4:57) - רק כשהמודל עבר ל"מצב זמנים" (3 ומעלה בחלק), כדי לא למחוק שעה אמיתית
      שנאמרה ("בשעה 8:00"). זמן שנכנס באמצע מילה ("ד 0:35וח") - המילה מחוברת בחזרה.
    - שורת פתיחה כמו "הנה התמלול:" / "إليكم תמלול השמע:".
    - אותיות ערביות בודדות בתמלול עברי."""
    if not text:
        return text
    from services.transcribe_v2 import strip_model_leak
    t = strip_model_leak(text, output_language)     # "מחשבות" של המודל שדלפו (אנגלית, טיוטות עם זמנים)
    if len(_TS_RE.findall(t)) >= 3:
        t = re.sub(r'[ \t]?' + _TS_RE.pattern + r'(?=[\u0590-\u05FF])', '', t)   # באמצע מילה - מחברים
        t = re.sub(r'[ \t]?' + _TS_RE.pattern + r'[ \t]?', ' ', t)
        t = re.sub(r'[ \t]{2,}', ' ', t)
        t = re.sub(r' +([.,:;?!])', r'\1', t)
    lines = t.split('\n')
    while lines and (not lines[0].strip() or _PREAMBLE_RE.match(lines[0].strip())):
        lines.pop(0)
    t = '\n'.join(lines)
    if output_language in ('he', 'yi'):
        t = re.sub(r'[\u0600-\u06FF]+', '', t)
    return '\n'.join(l.strip() for l in t.split('\n')).strip()


def _split_wav_chunks(audio_content, mime_type, chunk_seconds=300):
    """
    מפצל audio_content לחלקים של chunk_seconds שניות.
    אם הקובץ הוא WAV - מפצל frame by frame.
    אם הקובץ הוא וידאו (לא WAV) - מחזיר רשימה עם הקובץ המקורי (אין פיצול).
    מחזיר רשימת bytes, כל אחד קובץ WAV תקין.
    """
    import wave, io

    if mime_type.startswith('video/'):
        # וידאו - לא ניתן לפצל בקלות, נחזיר כמו שזה
        log.info("Video file - no chunking, returning as-is")
        return [audio_content]

    try:
        with wave.open(io.BytesIO(audio_content)) as wav_in:
            nchannels = wav_in.getnchannels()
            sampwidth = wav_in.getsampwidth()
            framerate = wav_in.getframerate()
            total_frames = wav_in.getnframes()
            all_frames = wav_in.readframes(total_frames)

        frames_per_chunk = framerate * chunk_seconds
        total_duration = total_frames // framerate
        log.info(f"Splitting {total_duration}s audio into {chunk_seconds}s chunks")

        chunks = []
        offset = 0  # offset בבייטים
        bytes_per_frame = nchannels * sampwidth

        while offset < len(all_frames):
            chunk_frame_bytes = frames_per_chunk * bytes_per_frame
            chunk_data = all_frames[offset:offset + chunk_frame_bytes]
            offset += chunk_frame_bytes

            buf = io.BytesIO()
            with wave.open(buf, 'wb') as wav_out:
                wav_out.setnchannels(nchannels)
                wav_out.setsampwidth(sampwidth)
                wav_out.setframerate(framerate)
                wav_out.writeframes(chunk_data)
            chunks.append(buf.getvalue())

        return chunks

    except Exception as e:
        log.warning(f"Could not split WAV into chunks: {e}, returning as single chunk")
        return [audio_content]


def _gemini_from_url(url, language='he', output_language='he'):
    log.info(f"Gemini: language={language}, output_language={output_language}")
    _cleanup_items = []
    try:
        import wave, audioop, io
        from google import genai
        from google.genai import types as gtypes

        api_key = os.environ.get('GOOGLE_API_KEY')
        client = genai.Client(api_key=api_key)

        # הקובץ לא נטען כולו לזיכרון (ראה services/audio_prep.py): נקרא מהדיסק או
        # מורד בזרימה, מומר ל-WAV 16kHz מונו בחלקים, ומפוצל לחלקי 5 דקות מהדיסק.
        from services import audio_prep
        CHUNK_SECONDS = 300  # 5 דקות
        src = audio_prep.open_source(url)
        _cleanup_items.append(src)
        file_size = os.path.getsize(src[0])
        log.info(f"Downloaded {file_size} bytes for Gemini")
        with open(src[0], 'rb') as _fh:
            _head = _fh.read(16)

        def _is_mp4(data):
            # MP4/MOV/M4A מתחילים ב-ftyp box לאחר 4 בייטים של גודל
            return len(data) > 8 and data[4:8] in (b'ftyp', b'moov', b'mdat', b'free', b'skip')

        url_lower = url.lower().split('?')[0]
        is_video_url = any(url_lower.endswith(ext) for ext in ('.mp4', '.mov', '.avi', '.mkv', '.3gp', '.m4v'))
        is_video = _is_mp4(_head) or is_video_url
        actual_duration = 0

        prepared = audio_prep.prepare_wav(src[0], replace_original=not src[1])
        if prepared:
            _cleanup_items.append(prepared)
            actual_duration = prepared[2]
            mime_type = 'audio/wav'
            log.info(f"Duration: {actual_duration}s, framerate: 16000Hz (מונו)")
            n_chunks = audio_prep.chunk_count(prepared[0], CHUNK_SECONDS)
            chunks = audio_prep.iter_wav_chunks(prepared[0], CHUNK_SECONDS)
        else:
            # לא הצלחנו להמיר (פורמט לא מוכר וגם ffmpeg לא עזר) - שולחים את המקור
            # כחלק אחד, כמו פעם. קובץ ענק כזה ממילא לא יעבור - עוצרים עם שגיאה ברורה.
            if file_size > 200 * 1024 * 1024:
                log.error(f"Gemini: קובץ של {file_size} bytes בפורמט שלא ניתן להמיר - לא נשלח")
                return None, 0, False
            mime_type = 'video/mp4' if is_video else 'audio/wav'
            with open(src[0], 'rb') as _fh:
                chunks = [_fh.read()]
            n_chunks = 1
            log.warning(f"Could not convert to WAV, sending as-is to Gemini ({mime_type})")

        input_lang_map = {'he': 'עברית', 'yi': 'יידיש', 'en': 'English'}
        input_lang_name = input_lang_map.get(language, 'עברית')

        if output_language == 'he':
            output_instruction = 'כתוב את התמלול בעברית בלבד. אל תשתמש באותיות לטיניות.'
        elif output_language == 'yi':
            output_instruction = 'שרייב די טראנסקריפציע אויף יידיש בלעבד.'
        else:
            output_instruction = 'Write the transcription in English only.'

        if language == 'yi' and output_language == 'yi':
            yiddish_instruction = """
הדובר מדבר יידיש אשכנזית חסידית. שים לב:
- ישנם ביטויים, פסוקים וציטוטים בעברית/ארמית בהגייה אשכנזית — השאר אותם כפי שנאמרו בעברית, אל תתרגם ליידיש.
- מילים עבריות כמו "תורה", "שבת", "גמרא", "רבי" — כתוב בעברית.
- רק המשפטים שנאמרו ביידיש — כתוב ביידיש."""
        elif language == 'yi' and output_language == 'he':
            yiddish_instruction = """
הדובר מדבר יידיש אשכנזית חסידית. תרגם הכל לעברית תקנית.
ביטויים ופסוקים בעברית/ארמית — כתוב בעברית כפי שהם.
אל תשאיר אף מילה ביידיש — תרגם הכל לעברית."""
        else:
            yiddish_instruction = ''

        # מקוצר (פחות טוקנים) + איסור מפורש להחליף שמות - בעבר "תיקן" שמות לשמות מוכרים יותר
        prompt = f"""תמלל את השמע במדויק, מילה במילה.
שפת הדובר: {input_lang_name}.
{output_instruction}{yiddish_instruction}
- אל תדלג, תסכם או תקצר. גם קטע לא ברור - כתוב מה שנשמע.
- כתוב רק מה שנאמר בפועל. אל תתקן ואל תחליף מילים.
- שמות אנשים, רבנים, ספרים, מוסדות ומקומות - בדיוק כפי שנאמרו, גם אם אינם מוכרים לך.
- מונחים תורניים, ארמית וראשי תיבות - בכתיב הנכון.
- הדובר עשוי לדבר או לצטט בהגייה אשכנזית-חסידית (למשל "בוריך אתוה", "תוירה", "שבס", "אלוקיינו"). תמלל לפי הכתיב העברי התקני של המילה ("ברוך אתה", "תורה", "שבת", "אלוקינו") - לא לפי איך שהיא נשמעת.
- בלי חותמות זמן (כמו 00:03), בלי כותרות, בלי משפט פתיחה (כמו "הנה התמלול") ובלי הערות.
- החזר רק את התמלול, כטקסט רציף עם פסקאות."""

        # תמלול כל חלק של 5 דקות בנפרד (החלקים נקראים מהדיסק אחד-אחד)
        log.info(f"Split into {n_chunks} chunks of up to {CHUNK_SECONDS}s each")
        _report_progress(10)

        # מנוע התמלול (הגדרה במנהל - transcribe_engine): v2 = הפרומפט החדש (ברירת מחדל), v1 = הישן,
        # transcribe = המודל הייעודי של Google לתמלול. ראו services/transcribe_v2.py
        from services import transcribe_v2 as TV2
        try:
            from models import Settings as _S
            _row = _S.query.filter_by(key='transcribe_engine').first()
            engine = (_row.value if _row else '') or 'v2'
            from services.transcribe_v3 import engine_override as _eo
            if _eo.get():
                engine = _eo.get()             # כלי ההשוואה במנהל: מנוע מסוים לתמלול הזה
        except Exception:
            engine = 'v2'
        if engine == 'transcribe' and language == 'en' and output_language == 'he':
            engine = 'v2'             # המודל הייעודי לא מתרגם מאנגלית
        log.info(f"Transcription engine: {engine}")
        v3_state = None
        stamps_tok = None
        if engine == 'v3':
            from services import transcribe_v3 as TV3
            v3_state = TV3.State()
            try:
                if TV3.options().get('stamps'):      # מראי מקום (ניסוי): זמן בהקלטה המקורית לאורך כל התמלול
                    stamps_tok = TV2.stamps_on.set(True)
            except Exception:
                pass
            try:
                # שלב 0: האזנה להקלטה כולה ותדריך (נושא, הברה, שמות, מקורות) - לפני הקטעים
                TV3.prepare(client, gtypes, prepared[0] if prepared else src[0], language, v3_state)
            except Exception as _pe:
                log.warning(f"v3 prepare failed: {_pe}")

        # זיהוי דיבור (services/vad.py): שולחים ל-Gemini רק את הדיבור, בחלקים שנחתכים בהפסקות.
        # שקט ורעש לא מגיעים למודל - אין לו ממה להמציא. כשל / כבוי - החיתוך הרגיל כל 5 דקות.
        vad_seconds = None
        if prepared and mime_type == 'audio/wav':
            from services import vad as VAD
            _plan = VAD.plan_for(prepared[0], CHUNK_SECONDS)
            if _plan:
                _p, _speech, _total = _plan
                try:
                    from services.transcribe_v3 import _report as _rep_var
                    _rep = _rep_var.get()
                    if isinstance(_rep, list):
                        _rep.append({'vad': {'speech': round(_speech), 'total': round(_total), 'chunks': len(_p)}})
                except Exception:
                    pass
                if _speech < 1.0:
                    log.warning(f"vad: no speech in {_total:.0f}s - not sent to the model")
                    return '[לא נמצא דיבור בהקלטה]', actual_duration or _total, False
                chunks = VAD.iter_speech_chunks(prepared[0], _p)
                n_chunks = len(_p)
                vad_seconds = [max(1, int(VAD.chunk_seconds(c))) for c in _p]
                log.info(f"vad: {_speech:.0f}s speech of {_total:.0f}s -> {n_chunks} chunks")

        transcript_parts = []
        prev_tail = ''
        for i, chunk_bytes in enumerate(chunks):
            chunk_num = i + 1
            seconds = vad_seconds[i] if vad_seconds else \
                max(1, min(CHUNK_SECONDS, (actual_duration or CHUNK_SECONDS * n_chunks) - i * CHUNK_SECONDS))
            log.info(f"Transcribing chunk {chunk_num}/{n_chunks} ({len(chunk_bytes)} bytes)")
            chunk_transcript = None
            for attempt in range(5):
                try:
                    if engine == 'transcribe':
                        try:
                            chunk_transcript = TV2.transcribe_dedicated(client, chunk_bytes, mime_type, language,
                                                                        output_language)
                        except Exception as te:
                            if TV2.dedicated_strict.get():     # כלי ההשוואה: רואים שנכשל, לא מחליפים ב-v2
                                if attempt < 2:
                                    raise                        # תקלה רגעית - עוד ניסיון
                                log.warning(f"Chunk {chunk_num}: dedicated transcribe model failed ({te})")
                                chunk_transcript = f'[חלק {chunk_num}: מנוע Google נכשל - {str(te)[:150]}]'
                                break
                            log.warning(f"Chunk {chunk_num}: dedicated transcribe model failed ({te}) - using v2")
                            chunk_transcript = TV2.transcribe_chunk(client, gtypes, chunk_bytes, mime_type, language,
                                                                    output_language, prev_tail, chunk_num, n_chunks, seconds)
                    elif engine == 'v3':
                        chunk_transcript = TV3.transcribe_chunk(client, gtypes, chunk_bytes, mime_type, language,
                                                                output_language, prev_tail, chunk_num, n_chunks,
                                                                seconds, v3_state)
                    elif engine == 'v1':
                        response = client.models.generate_content(
                            model='gemini-3.5-flash',
                            contents=[prompt, gtypes.Part.from_bytes(data=chunk_bytes, mime_type=mime_type)],
                            # בלי "חשיבה": תמלול לא צריך אותה, והיא מחויבת כמו טקסט יוצא ($9 למיליון)
                            config=gtypes.GenerateContentConfig(thinking_config=gtypes.ThinkingConfig(thinking_budget=0)),
                        )
                        chunk_transcript = response.text.strip()
                    else:
                        from services.transcribe_v3 import terms_rules as _tr   # שמות ומונחים של הלקוח
                        chunk_transcript = TV2.transcribe_chunk(client, gtypes, chunk_bytes, mime_type, language,
                                                                output_language, prev_tail, chunk_num, n_chunks, seconds,
                                                                extra_rules=_tr())
                    chunk_transcript = clean_model_transcript(chunk_transcript or '', output_language)
                    if stamps_tok is not None and chunk_transcript:
                        # הזמנים יחסיים לקובץ שנשלח (רק הדיבור / חלק של 5 דקות) - מתרגמים לזמן בהקלטה של הלקוח
                        if vad_seconds:
                            _fn = TV2.vad_time_mapper(_p[i], VAD.JOIN_SILENCE_S)
                        else:
                            _fn = (lambda _o: (lambda t: _o + t))(i * CHUNK_SECONDS)
                        chunk_transcript = TV2.map_stamps(chunk_transcript, _fn)
                    log.info(f"Chunk {chunk_num} done, {len(chunk_transcript)} chars")
                    break
                except Exception as ge:
                    log.warning(f"Chunk {chunk_num} attempt {attempt+1} failed: {ge}")
                    if attempt < 4:
                        time.sleep(15)
                    else:
                        log.error(f"Chunk {chunk_num} failed after 5 attempts, skipping")
            if chunk_transcript:
                transcript_parts.append(chunk_transcript)
                prev_tail = TV2.STAMP_RE.sub('', chunk_transcript)[-300:]
            _report_progress(10 + 80 * chunk_num / max(1, n_chunks))

        transcript = '\n\n'.join(transcript_parts) if transcript_parts else None
        if transcript and TV2.speakers_on.get():
            # זיהוי דוברים (לסיכום AI): שומרים את הגרסה עם הסימונים, וללקוח - בלי
            _out = TV2.speakers_out.get()
            if isinstance(_out, list):
                _out.append(transcript)
            transcript = TV2.strip_speakers(transcript)
        if transcript and TV2.STAMP_RE.search(transcript):
            transcript, _st = TV2.finalize_stamps(transcript)
            try:
                from services.transcribe_v3 import _report as _rep_var
                _rep = _rep_var.get()
                if isinstance(_rep, list) and _st:
                    _rep.append({'stamps': _st})
            except Exception:
                pass
        if transcript:
            log.info(f"All chunks merged, total {len(transcript)} chars")

        if language == 'yi' and output_language == 'he':
            log.info("Translating Yiddish to Hebrew...")
            for attempt in range(5):
                try:
                    translate_response = client.models.generate_content(
                        model='gemini-3.5-flash',
                        contents=[f"""תרגם את הטקסט הבא מיידיש לעברית תקנית.
ביטויים ופסוקים בעברית/ארמית — השאר כפי שהם.
החזר רק את הטקסט המתורגם ללא הערות.

טקסט לתרגום:
{transcript}"""],
                        config=gtypes.GenerateContentConfig(thinking_config=gtypes.ThinkingConfig(thinking_budget=0)),
                    )
                    transcript = translate_response.text.strip()
                    log.info(f"Translation completed, {len(transcript)} chars")
                    break
                except Exception as te:
                    log.warning(f"Translation attempt {attempt+1} failed: {te}")
                    if attempt < 4:
                        time.sleep(10)
                    else:
                        log.error("Translation failed after 5 attempts, using original")

        return transcript, actual_duration, is_video

    except Exception as e:
        log.error(f"Gemini error: {e}")
        return None, 0, False
    finally:
        _stok = locals().get('stamps_tok')
        if _stok is not None:
            try:
                from services import transcribe_v2 as _TV2
                _TV2.stamps_on.reset(_stok)
            except Exception:
                pass
        from services import audio_prep as _ap
        _ap.cleanup(*_cleanup_items)


def _gemini_pro_solo(url, language='he', output_language='he'):
    """
    גרסה נסיונית - תמלול בפעימה אחת בלבד באמצעות Gemini 3.1 Pro (gemini-3.1-pro-preview),
    עם פרומפט מורחב שמדגיש זיהוי הגייה אשכנזית-חסידית של עברית/ארמית.

    למשל: דובר אומר "בוריך אתוה" (הגייה אשכנזית) -> יש לתמלל "ברוך אתה" (כתיב עברי תקני),
    ולא להעתיק את ההגייה כפי שנשמעת.

    נגיש רק דרך ממשק הניהול (בדיקת תמלול), לא דרך ה-IVR או המייל.

    מחזיר: (transcript, actual_duration)
    """
    log.info(f"Gemini Pro solo: language={language}, output_language={output_language}")
    try:
        from google import genai
        from google.genai import types as gtypes

        api_key = os.environ.get('GOOGLE_API_KEY')
        client = genai.Client(api_key=api_key)

        audio_content, actual_duration = _download_and_prepare_audio(url)

        input_lang_map = {'he': 'עברית', 'yi': 'יידיש', 'en': 'English'}
        input_lang_name = input_lang_map.get(language, 'עברית')

        if output_language == 'he':
            output_instruction = 'כתוב את התמלול בעברית בלבד. אל תשתמש באותיות לטיניות.'
        elif output_language == 'yi':
            output_instruction = 'שרייב די טראנסקריפציע אויף יידיש בלעבד.'
        else:
            output_instruction = 'Write the transcription in English only.'

        if language == 'yi' and output_language == 'yi':
            yiddish_instruction = """
הדובר מדבר יידיש אשכנזית חסידית. שים לב:
- ישנם ביטויים, פסוקים וציטוטים בעברית/ארמית בהגייה אשכנזית — השאר אותם כפי שנאמרו בעברית, אל תתרגם ליידיש.
- מילים עבריות כמו "תורה", "שבת", "גמרא", "רבי" — כתוב בעברית.
- רק המשפטים שנאמרו ביידיש — כתוב ביידיש."""
        elif language == 'yi' and output_language == 'he':
            yiddish_instruction = """
הדובר מדבר יידיש אשכנזית חסידית. תרגם הכל לעברית תקנית.
ביטויים ופסוקים בעברית/ארמית — כתוב בעברית כפי שהם.
אל תשאיר אף מילה ביידיש — תרגם הכל לעברית."""
        else:
            yiddish_instruction = ''

        pronunciation_instruction = """
הוראה קריטית - זיהוי הגייה אשכנזית-חסידית של עברית וארמית:
הדובר/השומעים עשויים לצטט פסוקים, תפילות, משניות, גמרא וביטויים חז"ליים בהגייה אשכנזית-חסידית מסורתית,
שנשמעת אחרת מהעברית הישראלית המודרנית. עליך לזהות זאת ולתמלל בכתיב העברי/ארמי התקני והמדויק
של אותו מקור (לא לפי איך שזה נשמע, אלא לפי איך שזה כתוב במקור).

דוגמאות להמרת הגייה אשכנזית -> כתיב תקני (חובה לזהות תבניות כאלה ולתקן):
- "בוריך אתוה" / "בורוך אתאה" -> "ברוך אתה"
- "אדוינוי" / "אדונוי" -> "אדני" (כפי שמופיע בנוסח, ולא לכתוב "ה' " אם המקור כותב את השם המלא)
- "אלוקיינו" / "אלוקיינו מלך העוילום" -> "אלוקינו מלך העולם" (לפי הניקוד/כתיב המקובל בסידור)
- "כשם שעוסו ניסים" -> "כשם שעשו נסים"
- "תוירה" / "תויירה" -> "תורה"
- תנועות "וי"/"וא" שמייצגות "ה"/"ו" קמוצה/חולם בהגייה אשכנזית (כגון "שולוים" -> "שלום", "כוחיל" -> "כחל" וכו') - תמלל לפי הכתיב העברי הנכון של המילה, לא לפי התעתיק הפונטי.
- ת' רפה שנשמעת כ-"ס" (כגון "שבת" -> נשמע "שבס") - תמלל "שבת" (הכתיב הנכון), לא "שבס".

חשוב: זה חל **רק** על קטעי לשון הקודש (עברית/ארמית) שמצוטטים בתוך הדיבור (פסוקים, ברכות, מאמרי חז"ל,
שמות ומושגים תורניים) - לא על דיבור חולין רגיל. במקרה של ספק, בחר את הכתיב התקני/המקורי המוכר
של אותו מקור (כפי שהוא מופיע בתנ"ך/משנה/גמרא/סידור), ולא תעתיק פונטי של ההגייה."""

        prompt = f"""תמלל את קובץ השמע הזה במדויק.
שפת הדובר: {input_lang_name}.
{output_instruction}
{yiddish_instruction}
{pronunciation_instruction}
חשוב ביותר — תמלול מדויק ומלא:
- תמלל כל מילה ומילה ללא יוצא מן הכלל.
- אל תדלג על אף מילה, אפילו אם הקול לא ברור — כתוב את מה שנשמע גם אם אינך בטוח.
- אל תסכם, אל תקצר, אל תדלג על חלקים.
- שמור על מינוח תורני נכון, ארמית, ראשי תיבות וגרסאות.
- החזר רק את הטקסט המתומלל ללא הערות נוספות."""

        transcript = None
        for attempt in range(5):
            try:
                response = client.models.generate_content(
                    model='gemini-3.1-pro-preview',
                    contents=[
                        prompt,
                        gtypes.Part.from_bytes(data=audio_content, mime_type='audio/wav'),
                    ],
                )
                transcript = response.text.strip()
                log.info(f"Gemini Pro solo transcription completed, {len(transcript)} chars")
                break
            except Exception as ge:
                log.warning(f"Gemini Pro solo attempt {attempt+1} failed: {ge}")
                if attempt < 4:
                    time.sleep(15)
                else:
                    raise

        if language == 'yi' and output_language == 'he' and transcript:
            log.info("Translating Yiddish to Hebrew (Pro solo)...")
            for attempt in range(5):
                try:
                    translate_response = client.models.generate_content(
                        model='gemini-3.1-pro-preview',
                        contents=[f"""תרגם את הטקסט הבא מיידיש לעברית תקנית.
ביטויים ופסוקים בעברית/ארמית — השאר כפי שהם.
החזר רק את הטקסט המתורגם ללא הערות.

טקסט לתרגום:
{transcript}"""],
                    )
                    transcript = translate_response.text.strip()
                    log.info(f"Translation completed (Pro solo), {len(transcript)} chars")
                    break
                except Exception as te:
                    log.warning(f"Translation attempt {attempt+1} failed (Pro solo): {te}")
                    if attempt < 4:
                        time.sleep(10)
                    else:
                        log.error("Translation failed after 5 attempts (Pro solo), using original")

        return transcript, actual_duration

    except Exception as e:
        log.error(f"Gemini Pro solo error: {e}")
        return None, 0


def _download_and_prepare_audio(url):
    """מוריד את קובץ האודיו ומחזיר אותו כ-WAV 16kHz מונו. מחזיר (audio_bytes, actual_duration).
    ההמרה נעשית על הדיסק בחלקים (services/audio_prep.py) - בזיכרון נשאר רק הקובץ המוקטן."""
    from services import audio_prep
    src = audio_prep.open_source(url)
    prepared = None
    try:
        prepared = audio_prep.prepare_wav(src[0])
        path, actual_duration = (prepared[0], prepared[2]) if prepared else (src[0], 0)
        if not prepared:
            log.warning("could not process audio, using original")
        with open(path, 'rb') as fh:
            return fh.read(), actual_duration
    finally:
        audio_prep.cleanup(prepared, src)


def _gemini_review_pass(url, language='he', output_language='he'):
    """
    גרסה נסיונית - 'תמלול מקצועי' חדש המבוסס על Gemini בלבד (במקום אלף בוט).

    שלב 1: תמלול ראשוני רגיל (כמו ב-_gemini_from_url).
    שלב 2: Gemini מאזין לקובץ האודיו שוב, **תוך כדי קריאת התמלול הראשוני**,
            ומתבקש לאתר ולתקן טעויות - מילים שלא הובנו נכון, שמות, מינוחים
            תורניים, פיסוק - מבלי לשנות את התוכן/המשמעות.

    נגיש רק דרך ממשק הניהול (בדיקת תמלול), לא דרך ה-IVR או המייל,
    כך שניתן להשוות תוצאות לפני החלפת אלף בוט.

    מחזיר: (transcript_final, actual_duration, transcript_raw_first_pass)
    """
    transcript_raw, actual_duration, _ = _gemini_from_url(url, language, output_language)
    if not transcript_raw:
        return None, 0, None

    try:
        from google import genai
        from google.genai import types as gtypes

        api_key = os.environ.get('GOOGLE_API_KEY')
        client = genai.Client(api_key=api_key)

        audio_content, _ = _download_and_prepare_audio(url)

        output_lang_map = {'he': 'עברית', 'yi': 'יידיש', 'en': 'English'}
        output_lang_name = output_lang_map.get(output_language, 'עברית')

        review_prompt = f"""לפניך הקלטת שמע ותמלול ראשוני שלה (בשפה: {output_lang_name}).
האזן להקלטה במלואה תוך כדי קריאת התמלול הראשוני, והפק גרסה מתוקנת ומדויקת יותר.

הנחיות:
- תקן מילים שתומללו בצורה שגויה (כתיב, שמות, מינוחים תורניים, ראשי תיבות, ביטויים בארמית/עברית).
- תקן פיסוק וחלוקה למשפטים/פסקאות לפי מה שנשמע בפועל.
- אם יש מילים/קטעים שבתמלול הראשוני סומנו כלא ברורים או הושמטו, האזן להם שוב ונסה למלא אותם.
- אל תשנה את המשמעות, אל תסכם, אל תקצר, אל תוסיף תוכן שלא נאמר.
- אם התמלול הראשוני נכון ומדויק כפי שהוא - החזר אותו כמו שהוא, ללא שינוי מיותר.
- החזר רק את התמלול המתוקן הסופי, ללא הערות, הסברים, או ציון השינויים שנעשו.

תמלול ראשוני:
{transcript_raw}"""

        transcript_final = transcript_raw
        for attempt in range(5):
            try:
                response = client.models.generate_content(
                    model='gemini-3.5-flash',
                    contents=[
                        review_prompt,
                        gtypes.Part.from_bytes(data=audio_content, mime_type='audio/wav'),
                    ],
                )
                reviewed = response.text.strip()
                if reviewed:
                    transcript_final = reviewed
                log.info(f"Gemini review pass completed, {len(transcript_final)} chars")
                break
            except Exception as ge:
                log.warning(f"Gemini review pass attempt {attempt+1} failed: {ge}")
                if attempt < 4:
                    time.sleep(15)
                else:
                    log.error("Gemini review pass failed after 5 attempts, using first-pass transcript")

        return transcript_final, actual_duration, transcript_raw

    except Exception as e:
        log.error(f"Gemini review pass error: {e}")
        return transcript_raw, actual_duration, transcript_raw


def _gemini_dual_transcribe_and_merge(url, language='he', output_language='he', merge_model='gemini-3.5-flash'):
    """
    גרסה נסיונית - 'תמלול מקצועי' חדש המבוסס על Gemini בלבד (במקום אלף בוט).

    שלב 1: תמלול עצמאי ראשון - "שמיעה" מלאה של הקובץ (כמו _gemini_from_url).
    שלב 2: תמלול עצמאי שני - "שמיעה" נוספת ועצמאית של אותו קובץ, בלי לראות
            את התמלול הראשון, כך שלא נוצר "עיגון" לתמלול קודם.
    שלב 3: מעבר מיזוג - מודל (Flash או Pro, לפי merge_model) מאזין לאודיו
            בנוסף לשני התמלולים, ומחליט/ממזג לגרסה הסופית המדויקת ביותר.

    נגיש רק דרך ממשק הניהול (בדיקת תמלול), לא דרך ה-IVR או המייל.

    מחזיר: (transcript_final, actual_duration, transcript_a, transcript_b)
    """
    transcript_a, actual_duration, _ = _gemini_from_url(url, language, output_language)
    if not transcript_a:
        return None, 0, None, None

    # תמלול עצמאי שני - "שמיעה" נוספת ונפרדת, בלי לדעת על התמלול הראשון
    transcript_b, _, __ = _gemini_from_url(url, language, output_language)
    if not transcript_b:
        # אם התמלול השני נכשל - נמשיך עם הראשון בלבד (בלי מיזוג)
        return transcript_a, actual_duration, transcript_a, None

    try:
        from google import genai
        from google.genai import types as gtypes

        api_key = os.environ.get('GOOGLE_API_KEY')
        client = genai.Client(api_key=api_key)

        audio_content, _ = _download_and_prepare_audio(url)

        output_lang_map = {'he': 'עברית', 'yi': 'יידיש', 'en': 'English'}
        output_lang_name = output_lang_map.get(output_language, 'עברית')

        merge_prompt = f"""לפניך הקלטת שמע, ושני תמלולים עצמאיים שלה (בשפה: {output_lang_name}) -
שניהם הופקו בנפרד ע"י תמלול אוטומטי מאותו קובץ, ולכן הם עלולים להיות שונים זה מזה במקומות מסוימים.

האזן להקלטה במלואה, והשתמש בשני התמלולים כרפרנס, כדי להפיק גרסה אחת סופית - המדויקת ביותר.

הנחיות:
- במקומות שבהם שני התמלולים זהים - זה כנראה נכון, אין צורך לשנות.
- במקומות שבהם הם שונים זה מזה - האזן בקפידה לקטע המתאים בהקלטה, והכרע מי משניהם (או ניסוח שלישי) נכון יותר.
- תקן גם שגיאות נוספות שאתה שומע בהקלטה ולא מופיעות נכון באף אחד משני התמלולים (כתיב, שמות, מינוחים תורניים, ראשי תיבות, ביטויים בארמית/עברית, פיסוק).
- אל תשנה את המשמעות, אל תסכם, אל תקצר, אל תוסיף תוכן שלא נאמר בהקלטה.
- החזר רק את התמלול הסופי הממוזג, ללא הערות, הסברים, או ציון ההבדלים/ההכרעות.

תמלול א':
{transcript_a}

תמלול ב':
{transcript_b}"""

        transcript_final = transcript_a
        for attempt in range(5):
            try:
                response = client.models.generate_content(
                    model=merge_model,
                    contents=[
                        merge_prompt,
                        gtypes.Part.from_bytes(data=audio_content, mime_type='audio/wav'),
                    ],
                )
                merged = response.text.strip()
                if merged:
                    transcript_final = merged
                log.info(f"Gemini dual-transcribe merge ({merge_model}) completed, {len(transcript_final)} chars")
                break
            except Exception as ge:
                log.warning(f"Gemini merge ({merge_model}) attempt {attempt+1} failed: {ge}")
                if attempt < 4:
                    time.sleep(15)
                else:
                    log.error(f"Gemini merge ({merge_model}) failed after 5 attempts, using first transcript")

        return transcript_final, actual_duration, transcript_a, transcript_b

    except Exception as e:
        log.error(f"Gemini dual-transcribe merge error: {e}")
        return transcript_a, actual_duration, transcript_a, transcript_b


def _get_setting(key, default=''):
    from models import Settings
    s = Settings.query.filter_by(key=key).first()
    return s.value if s else default


FONTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'assets', 'fonts')
FONT_DISPLAY_NAME = 'Frank Ruhl Libre'  # גופן עברי מסוגנן וקלאסי (עיתונים/ספרים), במקום David/Narkisim הפשוטים
FONT_REGULAR_PATH = os.path.join(FONTS_DIR, 'FrankRuhlLibre-Regular.ttf')
FONT_BOLD_PATH = os.path.join(FONTS_DIR, 'FrankRuhlLibre-Bold.ttf')

# רשימת אלמנטי pPr שחייבים לבוא אחרי w:bidi, לפי סדר הסכימה של OOXML.
# קריטי: אם w:bidi לא נכנס לפני w:jc וכו', וורד מתעלם ממנו בשקט וההתחלה מימין לא באמת קורית.
_BIDI_SUCCESSORS = (
    'w:adjustRightInd', 'w:snapToGrid', 'w:spacing', 'w:ind', 'w:contextualSpacing',
    'w:mirrorIndents', 'w:suppressOverlap', 'w:jc', 'w:textDirection', 'w:textAlignment',
    'w:textboxTightWrap', 'w:outlineLvl', 'w:divId', 'w:cnfStyle', 'w:rPr', 'w:sectPr', 'w:pPrChange'
)


def _obfuscate_font(font_bytes, guid_str):
    """מבצע XOR obfuscation ל-32 הבתים הראשונים של קובץ הגופן, לפי אלגוריתם ה-Font Embedding התקני של ECMA-376."""
    key = bytes.fromhex(guid_str.replace('-', ''))[::-1]
    data = bytearray(font_bytes)
    for i in range(32):
        data[i] ^= key[i % 16]
    return bytes(data)


def _embed_font_in_docx(docx_bytes, font_name, regular_path, bold_path=None):
    """
    מטמיע גופן (TrueType) בפועל בתוך קובץ ה-docx, כך שהמסמך ייראה זהה אצל כל נמען
    גם אם הגופן לא מותקן אצלו במחשב (בין אם פותח בוורד, בין אם מומר ל-PDF לפקס דרך LibreOffice).
    """
    import io as _io
    import re as _re
    import uuid as _uuid
    import zipfile as _zipfile

    if not os.path.exists(regular_path):
        log.warning(f"Font embed skipped: file not found at {regular_path}")
        return docx_bytes

    W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    R_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    PR_NS = 'http://schemas.openxmlformats.org/package/2006/relationships'

    try:
        zin = _zipfile.ZipFile(_io.BytesIO(docx_bytes))
        data = {n: zin.read(n) for n in zin.namelist()}
        zin.close()

        with open(regular_path, 'rb') as f:
            regular_bytes = f.read()
        guid_regular = str(_uuid.uuid4()).upper()
        data['word/fonts/font1.odttf'] = _obfuscate_font(regular_bytes, guid_regular)
        rels_entries = [('rId1', 'font1.odttf')]

        embed_bold_tag = ''
        if bold_path and os.path.exists(bold_path):
            with open(bold_path, 'rb') as f:
                bold_bytes = f.read()
            guid_bold = str(_uuid.uuid4()).upper()
            data['word/fonts/font2.odttf'] = _obfuscate_font(bold_bytes, guid_bold)
            rels_entries.append(('rId2', 'font2.odttf'))
            embed_bold_tag = f'<w:embedBold r:id="rId2" w:fontKey="{{{guid_bold}}}"/>'

        data['word/fontTable.xml'] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:fonts xmlns:w="{W_NS}" xmlns:r="{R_NS}">'
            f'<w:font w:name="{font_name}">'
            # מטא-דאטה שוורד (בניגוד ל-LibreOffice) דורש בפועל כדי לסמוך על הגופן המוטמע
            # עבור טקסט בעברית (complex script) - בלעדיה וורד נופל בשקט לגופן חלופי כלשהו
            # אצל מי שאין לו את הגופן מותקן. הערכים חושבו ישירות מטבלת ה-OS/2 של קובץ הגופן עצמו.
            '<w:panose1 w:val="00000000000000000000"/>'
            '<w:charset w:val="B1"/>'  # B1 = Hebrew charset
            '<w:family w:val="auto"/>'
            '<w:pitch w:val="variable"/>'
            '<w:sig w:usb0="A00008EF" w:usb1="4001205B" w:usb2="00000008" w:usb3="00000000" '
            'w:csb0="200000B3" w:csb1="00000000"/>'
            f'<w:embedRegular r:id="rId1" w:fontKey="{{{guid_regular}}}"/>'
            f'{embed_bold_tag}'
            '</w:font></w:fonts>'
        ).encode('utf-8')

        font_rels_items = ''.join(
            f'<Relationship Id="{rid}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/font" '
            f'Target="fonts/{fname}"/>'
            for rid, fname in rels_entries
        )
        data['word/_rels/fontTable.xml.rels'] = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{PR_NS}">{font_rels_items}</Relationships>'
        ).encode('utf-8')

        ct_xml = data['[Content_Types].xml'].decode('utf-8')
        if 'odttf' not in ct_xml:
            ct_xml = ct_xml.replace(
                '</Types>',
                '<Default Extension="odttf" '
                'ContentType="application/vnd.openxmlformats-officedocument.obfuscatedFont"/></Types>'
            )
        if 'fontTable.xml' not in ct_xml:
            ct_xml = ct_xml.replace(
                '</Types>',
                '<Override PartName="/word/fontTable.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.fontTable+xml"/></Types>'
            )
        data['[Content_Types].xml'] = ct_xml.encode('utf-8')

        doc_rels_xml = data['word/_rels/document.xml.rels'].decode('utf-8')
        if 'Target="fontTable.xml"' not in doc_rels_xml:
            existing_ids = _re.findall(r'Id="rId(\d+)"', doc_rels_xml)
            next_id = max(int(x) for x in existing_ids) + 1 if existing_ids else 1
            new_rel = (
                f'<Relationship Id="rId{next_id}" '
                f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/fontTable" '
                f'Target="fontTable.xml"/>'
            )
            doc_rels_xml = doc_rels_xml.replace('</Relationships>', new_rel + '</Relationships>')
            data['word/_rels/document.xml.rels'] = doc_rels_xml.encode('utf-8')

        out = _io.BytesIO()
        with _zipfile.ZipFile(out, 'w', _zipfile.ZIP_DEFLATED) as zout:
            for n, content in data.items():
                zout.writestr(n, content)
        return out.getvalue()
    except Exception as e:
        log.error(f"Font embed error (falling back to non-embedded docx): {e}")
        return docx_bytes


def add_no_expand_shift_return(doc):
    """מוסיף ל-settings.xml את w:doNotExpandShiftReturn (בתוך w:compat) - ראה
    הערה ב-_build_word_doc. בטוח להפעלה חוזרת."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    settings_el = doc.settings.element
    compat = settings_el.find(qn('w:compat'))
    if compat is None:
        compat = OxmlElement('w:compat')
        settings_el.append(compat)
    if compat.find(qn('w:doNotExpandShiftReturn')) is None:
        # בסכימה doNotExpandShiftReturn בא לפני useFELayout והגדרות compatSetting
        compat.insert(0, OxmlElement('w:doNotExpandShiftReturn'))


def _build_word_doc(name, duration_str, transcript_fixed, transcript_raw=None, title='תמלול שיחה', call_time=None,
                    brand=None, items=None, cover_title=None, summary=None):
    """brand (אזור המוסד): {'logo': bytes|None, 'title': str, 'subtitle': str} - כותרת עליונה עם לוגו ושם המוסד.
    items: [(כותרת, שורת פרטים, תמלול)] - כמה תמלולים במסמך אחד, כל אחד מעמוד חדש (הורדה מרוכזת)."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor
    from datetime import datetime
    import io

    FONT_NAME = FONT_DISPLAY_NAME

    if call_time is None:
        try:
            from zoneinfo import ZoneInfo
            call_time = datetime.now(ZoneInfo('Asia/Jerusalem'))
        except Exception:
            call_time = datetime.now()
    time_str = call_time.strftime('%d/%m/%Y %H:%M')

    _RPR_RTL_SUCCESSORS = ('w:cs', 'w:em', 'w:lang', 'w:eastAsianLayout', 'w:specVanish', 'w:oMath')

    def add_bidi(paragraph):
        pPr = paragraph._p.get_or_add_pPr()
        bidi = OxmlElement('w:bidi')
        pPr.insert_element_before(bidi, *_BIDI_SUCCESSORS)
        # מסמן גם את "סימן הפסקה" עצמו כ-RTL - קריטי לוורד (בניגוד ל-LibreOffice)
        # כדי שסימני פיסוק בסוף השורה (נקודה, סימן שאלה) יתמקמו נכון ולא "יברחו" לתחילת השורה
        mark_rPr = pPr.find(qn('w:rPr'))
        if mark_rPr is None:
            mark_rPr = OxmlElement('w:rPr')
            pPr.insert_element_before(mark_rPr, 'w:sectPr', 'w:pPrChange')
        mark_rtl = mark_rPr.find(qn('w:rtl'))
        if mark_rtl is None:
            mark_rtl = OxmlElement('w:rtl')
            mark_rPr.insert_element_before(mark_rtl, *_RPR_RTL_SUCCESSORS)
        mark_lang = mark_rPr.find(qn('w:lang'))
        if mark_lang is None:
            mark_lang = OxmlElement('w:lang')
            mark_rPr.append(mark_lang)
        mark_lang.set(qn('w:val'), 'he-IL')
        mark_lang.set(qn('w:bidi'), 'he-IL')

    def set_rtl(paragraph, justify=False):
        paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY if justify else WD_ALIGN_PARAGRAPH.RIGHT
        if not justify:
            # זה התיקון האמיתי לכותרות (ולכל פסקה RIGHT לא-מיושרת) שנראו זזות
            # שמאלה בוורד: בתוך פסקת bidi, וורד קורא jc="right" כ"ימין הלוגי"
            # (לפי כיוון קריאה), שבפועל נופל על שמאל הפיזי של העמוד - זה קורה
            # רק ל-right/left הפיזיים, ולכן פסקאות מיושרות לשני הצדדים
            # (jc="both", justify=True) לא נפגעות מזה בכלל. "start" הוא הערך
            # שוורד בפועל ממפה נכון לימין הפיזי בפסקת RTL.
            pPr = paragraph._p.get_or_add_pPr()
            jc = pPr.find(qn('w:jc'))
            if jc is not None:
                jc.set(qn('w:val'), 'start')
        add_bidi(paragraph)

    def clear_indent(paragraph):
        """מאפס הזחה (w:ind) שמגיעה בירושה מסגנונות ה-Title/Heading המובנים
        של וורד. בלעדי זה, למרות ש-jc מוגדר right, תיבת הטקסט של הכותרת
        עצמה יכולה להיות מוזחת מהשוליים האמיתיים של העמוד - מה שגורם לכותרת
        להיראות "זזה" שמאלה בפועל כשפותחים את הקובץ בוורד."""
        pf = paragraph.paragraph_format
        pf.left_indent = 0
        pf.right_indent = 0
        pf.first_line_indent = 0

    def set_hebrew_font(run, size=None):
        run.font.name = FONT_NAME
        if size:
            run.font.size = size
        rPr = run._r.get_or_add_rPr()
        rFonts = rPr.find(qn('w:rFonts'))
        if rFonts is None:
            rFonts = OxmlElement('w:rFonts')
            rPr.append(rFonts)
        rFonts.set(qn('w:cs'), FONT_NAME)
        rFonts.set(qn('w:ascii'), FONT_NAME)
        rFonts.set(qn('w:hAnsi'), FONT_NAME)
        # w:rtl (ברמת ה-run) - בלעדיו וורד לפעמים מסדר סימני פיסוק/תווים ניטרליים
        # (נקודה, סימן שאלה) לפי כיווניות ברירת המחדל (LTR) במקום לפי הקשר עברי
        rtl = rPr.find(qn('w:rtl'))
        if rtl is None:
            rtl = OxmlElement('w:rtl')
            rPr.insert_element_before(rtl, *_RPR_RTL_SUCCESSORS)
        lang = rPr.find(qn('w:lang'))
        if lang is None:
            lang = OxmlElement('w:lang')
            rPr.append(lang)
        lang.set(qn('w:val'), 'he-IL')
        lang.set(qn('w:bidi'), 'he-IL')

    def add_bottom_border(paragraph):
        pPr = paragraph._p.get_or_add_pPr()
        pBdr = OxmlElement('w:pBdr')
        bottom = OxmlElement('w:bottom')
        bottom.set(qn('w:val'), 'single')
        bottom.set(qn('w:sz'), '6')
        bottom.set(qn('w:space'), '4')
        bottom.set(qn('w:color'), '999999')
        pBdr.append(bottom)
        # w:pBdr חייב לבוא במקום הנכון בסכימה (לפני shd/tabs/bidi/jc/rPr וכו'),
        # אחרת זו עוד הפרה שקטה של סדר ה-XML שוורד עלול להתעלם ממנה
        pPr.insert_element_before(
            pBdr, 'w:shd', 'w:tabs', 'w:suppressAutoHyphens', 'w:kinsoku', 'w:wordWrap',
            'w:overflowPunct', 'w:topLinePunct', 'w:autoSpaceDE', 'w:autoSpaceDN', 'w:bidi', *_BIDI_SUCCESSORS
        )

    def add_page_number_field(paragraph):
        """שדה מספר עמוד אוטומטי, מוצג תמיד בספרות (1, 2, 3...) ולא באותיות."""
        run = paragraph.add_run()
        fld_begin = OxmlElement('w:fldChar')
        fld_begin.set(qn('w:fldCharType'), 'begin')
        instr = OxmlElement('w:instrText')
        instr.set(qn('xml:space'), 'preserve')
        instr.text = 'PAGE'
        fld_end = OxmlElement('w:fldChar')
        fld_end.set(qn('w:fldCharType'), 'end')
        run._r.append(fld_begin)
        run._r.append(instr)
        run._r.append(fld_end)
        set_hebrew_font(run, size=Pt(10))
        run.font.color.rgb = RGBColor(0x80, 0x80, 0x80)

    def add_footer(doc):
        section = doc.sections[0]
        footer = section.footer
        footer_para = footer.paragraphs[0]
        footer_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
        add_bidi(footer_para)
        run = footer_para.add_run('הופק באמצעות מערכת תמלול פון 03-3131795   |   עמוד ')
        set_hebrew_font(run, size=Pt(11))
        run.font.color.rgb = RGBColor(0x80, 0x80, 0x80)
        add_page_number_field(footer_para)

    doc = Document()

    # --- הגדרת עברית כשפת ברירת המחדל של כל המסמך ---
    # פותר את הבעיה שתיקון טקסט קיים / הקלדת שורות קצרות חדשות "נופלת" לאנגלית,
    # ושהחלפת שפה ידנית באמצע העבודה מקטינה את הכתב.
    doc.core_properties.language = 'he-IL'

    normal_style = doc.styles['Normal']
    normal_style.font.name = FONT_NAME
    normal_pPr = normal_style.element.get_or_add_pPr()
    normal_pPr_bidi = OxmlElement('w:bidi')
    normal_pPr.insert_element_before(normal_pPr_bidi, *_BIDI_SUCCESSORS)
    normal_rPr = normal_style.element.get_or_add_rPr()
    n_rFonts = normal_rPr.find(qn('w:rFonts'))
    if n_rFonts is None:
        n_rFonts = OxmlElement('w:rFonts')
        normal_rPr.append(n_rFonts)
    n_rFonts.set(qn('w:cs'), FONT_NAME)
    n_rFonts.set(qn('w:ascii'), FONT_NAME)
    n_rFonts.set(qn('w:hAnsi'), FONT_NAME)
    n_rtl = OxmlElement('w:rtl')
    normal_rPr.insert_element_before(n_rtl, 'w:cs', 'w:em', 'w:lang', 'w:eastAsianLayout', 'w:specVanish', 'w:oMath')
    n_lang = OxmlElement('w:lang')
    n_lang.set(qn('w:val'), 'he-IL')
    n_lang.set(qn('w:eastAsia'), 'he-IL')
    n_lang.set(qn('w:bidi'), 'he-IL')
    normal_rPr.append(n_lang)

    # אותו דבר גם ברמת הסגנונות "Title" ו-"Heading 1" עצמם (לא רק בפסקאות שמשתמשות בהם) -
    # כדי שכותרות יהיו RTL כברירת מחדל של הסגנון ולא יסתמכו רק על עקיפה ידנית לכל פסקה.
    # מאפסים גם הזחה בסגנון עצמו (w:ind) - התבנית המובנית של וורד לפעמים
    # מגדירה שם הזחה שגורמת לכותרת להיראות זזה שמאלה, גם כשה-jc בפועל right.
    for style_name in ('Title', 'Heading 1'):
        try:
            style = doc.styles[style_name]
            style_el = style.element
        except KeyError:
            continue
        style_pPr = style_el.get_or_add_pPr()
        style_bidi = OxmlElement('w:bidi')
        style_pPr.insert_element_before(style_bidi, *_BIDI_SUCCESSORS)
        style.paragraph_format.left_indent = 0
        style.paragraph_format.right_indent = 0
        style.paragraph_format.first_line_indent = 0

    # settings.xml - קובע את שפת ברירת המחדל לתיקון אוטומטי/איות עבור טקסט חדש שיוקלד
    settings_el = doc.settings.element
    theme_font_lang = settings_el.find(qn('w:themeFontLang'))
    if theme_font_lang is None:
        theme_font_lang = OxmlElement('w:themeFontLang')
        settings_el.append(theme_font_lang)
    theme_font_lang.set(qn('w:bidi'), 'he-IL')

    # שורה שנגמרת במעבר שורה ידני (Shift+Enter) בפסקה מיושרת-לשני-הצדדים נמתחת
    # בוורד לרוחב מלא - כך נראה סוף כל קטע בתמלול שנגמר באמצע שורה. ההגדרה הזו
    # (תאימות "אל תמתח שורות שנגמרות במעבר שורה") משאירה אותן צמודות לצד הימני.
    add_no_expand_shift_return(doc)

    # מסמן לוורד שיש גופנים מוטמעים בקובץ, כך שהם ישמשו גם אצל נמענים שאין להם את הגופן מותקן
    embed_ttf = OxmlElement('w:embedTrueTypeFonts')
    settings_el.insert_element_before(
        embed_ttf, 'w:embedSystemFonts', 'w:saveSubsetFonts', 'w:saveFormsData', 'w:mirrorMargins',
        'w:alignBordersAndEdges', 'w:bordersDoNotSurroundHeader', 'w:bordersDoNotSurroundFooter',
        'w:gutterAtTop', 'w:hideSpellingErrors', 'w:hideGrammaticalErrors', 'w:activeWritingStyle',
        'w:proofState', 'w:formsDesign', 'w:attachedTemplate', 'w:linkStyles', 'w:themeFontLang'
    )

    section = doc.sections[0]
    sectPr = section._sectPr
    bidi_doc = OxmlElement('w:bidi')
    sectPr.append(bidi_doc)

    # מספרי עמודים בספרות רגילות (1,2,3) ולא באותיות עבריות (א,ב,ג) - ברירת המחדל במסמך RTL
    pgNumType = OxmlElement('w:pgNumType')
    pgNumType.set(qn('w:fmt'), 'decimal')
    sectPr.append(pgNumType)

    add_footer(doc)

    if brand:
        hp = section.header.paragraphs[0]
        set_rtl(hp)
        if brand.get('logo'):
            try:
                from docx.shared import Cm
                hp.add_run().add_picture(io.BytesIO(brand['logo']), height=Cm(1.6))
                hp.add_run('   ')
            except Exception as e:
                log.warning(f'Word: הלוגו לא נוסף ({e})')
        r_brand = hp.add_run(brand.get('title') or '')
        set_hebrew_font(r_brand, size=Pt(15))
        r_brand.bold = True
        r_brand.font.color.rgb = RGBColor(0x0E, 0x7A, 0x55)
        if brand.get('subtitle'):
            hp.add_run('\n')
            r_sub = hp.add_run(brand['subtitle'])
            set_hebrew_font(r_sub, size=Pt(10))
            r_sub.font.color.rgb = RGBColor(0x64, 0x70, 0x8A)
        add_bottom_border(hp)

    if items is None:
        items = [(title, f'לקוח: {name}   |   תאריך ושעה: {time_str}   |   משך: {duration_str}', transcript_fixed, 'פרטי לקוח')]
    if cover_title:
        cover = doc.add_heading(cover_title, 0)
        set_rtl(cover)
        clear_indent(cover)
        for run in cover.runs:
            set_hebrew_font(run)
    for idx, item in enumerate(items):
        it_title, it_info, it_text = item[0], item[1], item[2]
        it_details = item[3] if len(item) > 3 else 'פרטים'
        title_heading = doc.add_heading(it_title, 0 if not cover_title else 1)
        if idx > 0 or cover_title:
            title_heading.paragraph_format.page_break_before = True
        set_rtl(title_heading)
        clear_indent(title_heading)
        for run in title_heading.runs:
            set_hebrew_font(run)

        if it_info:
            h_details = doc.add_heading(it_details, level=1 if not cover_title else 2)
            set_rtl(h_details)
            clear_indent(h_details)
            for run in h_details.runs:
                set_hebrew_font(run)

            p_info = doc.add_paragraph(it_info)
            set_rtl(p_info)
            add_bottom_border(p_info)
            for run in p_info.runs:
                set_hebrew_font(run, size=Pt(11))

        # סיכום AI (אם נוצר) - לפני התמלול (services/ai_summary)
        if summary and idx == 0 and not cover_title:
            hs = doc.add_heading('✨ סיכום AI', level=1)
            set_rtl(hs)
            clear_indent(hs)
            for run in hs.runs:
                set_hebrew_font(run)
            for line in summary.split('\n'):
                ln = line.strip()
                if not ln:
                    continue
                if ln.startswith('## '):
                    ph = doc.add_heading(ln[3:], level=2)
                    set_rtl(ph)
                    clear_indent(ph)
                    for run in ph.runs:
                        set_hebrew_font(run)
                    continue
                pp = doc.add_paragraph()
                set_rtl(pp, justify=not ln.startswith('• '))
                rr = pp.add_run((ln[2:] if ln.startswith('# ') else ln).replace('**', ''))
                set_hebrew_font(rr, size=Pt(14 if ln.startswith('# ') else 12))
                if ln.startswith('# '):
                    rr.bold = True
            pn = doc.add_paragraph()
            set_rtl(pn)
            add_bottom_border(pn)
            rn = pn.add_run('הסיכום נוצר אוטומטית מהתמלול וייתכנו בו טעויות. הנוסח המחייב הוא התמלול המלא.')
            set_hebrew_font(rn, size=Pt(9))
            rn.font.color.rgb = RGBColor(0x6b, 0x72, 0x80)

        h1 = doc.add_heading('תמלול', level=1 if not cover_title else 2)
        set_rtl(h1)
        clear_indent(h1)
        for run in h1.runs:
            set_hebrew_font(run)

        p = doc.add_paragraph()
        set_rtl(p, justify=True)
        run_body = p.add_run(it_text or '')
        set_hebrew_font(run_body, size=Pt(13))

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    docx_bytes = buf.read()

    # מטמיע את הגופן בפועל בקובץ, כדי שהמסמך ייראה אותו הדבר אצל כל נמען
    docx_bytes = _embed_font_in_docx(docx_bytes, FONT_NAME, FONT_REGULAR_PATH, FONT_BOLD_PATH)
    return docx_bytes


def convert_docx_bytes_to_pdf_bytes(docx_bytes):
    """ממיר בייטי DOCX כלשהם (כל doc שנבנה עם python-docx, כולל כתבי-היד
    שנבנים ב-routes/dictate.py._build_manuscript_docx) ל-PDF, באמצעות
    LibreOffice headless. הגושפנקא הזו הוצאה החוצה מתוך _build_pdf_for_fax
    (שהיה בנוי במקור רק סביב מסמך התמלול הספציפי מ-_build_word_doc) כדי
    שאפשר יהיה להשתמש בה גם לשליחת כתבי-יד/הגהות בפקס (routes/dictate.py) -
    אותה טכניקה בדיוק, מסמך Word שונה. מטמיעה את הפונטים כ-PDF וקטורי תקני
    (TrueType subset עם cmap מלא), נמנעת מבעיות ריבועים שחורים/טשטוש שקרו
    עם reportlab + רסטריזציה. מוגבלת ל-2 המרות בו-זמנית (_fax_pdf_semaphore)
    כי LibreOffice headless צורך הרבה RAM לכל המרה."""
    import subprocess
    import tempfile
    import uuid

    try:
        import shutil
        if not shutil.which('soffice'):
            log.error("PDF build error: soffice (LibreOffice) not found on PATH - check nixpacks.toml")
            return None

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, f'{uuid.uuid4().hex}.docx')
            with open(docx_path, 'wb') as f:
                f.write(docx_bytes)

            profile_dir = os.path.join(tmpdir, 'lo_profile')

            with _fax_pdf_semaphore:
                log.info("PDF fax: ממתין/מריץ המרת LibreOffice (מוגבל ל-2 בו-זמנית)")
                result = subprocess.run(
                    [
                        'soffice', '--headless',
                        f'-env:UserInstallation=file://{profile_dir}',
                        '--convert-to',
                        'pdf:writer_pdf_Export:{"Quality":{"type":"long","value":100},"ReduceImageResolution":{"type":"boolean","value":false},"SelectPdfVersion":{"type":"long","value":1}}',
                        '--outdir', tmpdir, docx_path
                    ],
                    capture_output=True, text=True, timeout=120
                )
            if result.returncode != 0:
                log.error(f"LibreOffice convert error: {result.stderr}")
                return None

            pdf_path = os.path.splitext(docx_path)[0] + '.pdf'
            if not os.path.exists(pdf_path):
                log.error(f"LibreOffice did not produce PDF. stdout={result.stdout} stderr={result.stderr}")
                return None

            with open(pdf_path, 'rb') as f:
                return f.read()

    except Exception as e:
        log.error(f"PDF build error: {e}")
        return None


def _build_pdf_for_fax(name, duration_str, transcript_fixed):
    """
    בונה PDF עם תמלול בעברית עבור שליחת פקס.
    משתמש באותו מסמך Word שנבנה למייל (_build_word_doc, RTL תקני דרך w:bidi)
    וממיר אותו ל-PDF (ראה convert_docx_bytes_to_pdf_bytes למעלה).
    """
    docx_bytes = _build_word_doc(name, duration_str, transcript_fixed)
    return convert_docx_bytes_to_pdf_bytes(docx_bytes)


def _normalize_israeli_phone(raw):
    """מנקה ומנרמל מספר טלפון ישראלי לפורמט מקומי (05XXXXXXXX / 0XXXXXXXXX)."""
    phone = (raw or '').strip().replace('-', '').replace(' ', '')
    if phone.startswith('+972'):
        phone = '0' + phone[4:]
    elif phone.startswith('972'):
        phone = '0' + phone[3:]
    return phone


FAX_UPLOAD_FOLDER = '/fax_out'

# --- שליחת פקס במייל דרך אקסטרה מובייל (Mail2Fax) ---
# שולחים מייל מהכתובת הרשומה אצלם (033131795@sheasystem.com) אל <מספר>@fax.exm.co.il,
# עם ה-PDF מצורף - והם מוציאים אותו כפקס. הספק נבחר בהגדרות (fax_provider):
# 'exm' (ברירת מחדל - אקסטרה מובייל) או 'yemot'. אין מעבר אוטומטי ביניהם.
# מזהה הפקס (EXM-...) נכתב בנושא המייל ובשם הקובץ, כדי שהתשובה של אקסטרה מובייל
# (אישור/כישלון) תשויך להקלטה הנכונה - handle_exm_fax_report.
EXM_FAX_DOMAIN = 'fax.exm.co.il'
FAX_PROVIDERS = {'exm': 'אקסטרה מובייל (מייל לפקס)', 'yemot': 'ימות המשיח'}


def fax_provider():
    try:
        from app import app
        from models import Settings
        with app.app_context():
            row = Settings.query.filter_by(key='fax_provider').first()
            v = row.value if row and row.value else 'exm'
    except Exception as e:
        log.warning(f'fax_provider: קריאת ההגדרה נכשלה ({e}) - ברירת מחדל אקסטרה מובייל')
        v = 'exm'
    return v if v in FAX_PROVIDERS else 'exm'


def _send_fax_via_exm(fax_number, pdf_bytes):
    """שולח את ה-PDF במייל לאקסטרה מובייל. מחזיר (ok, campaign_id, error, step)."""
    import base64 as _b64
    import uuid as _uuid
    sender = os.environ.get('EXM_FAX_FROM', '033131795@sheasystem.com')
    to = f'{fax_number}@{EXM_FAX_DOMAIN}'
    cid = 'EXM-' + _uuid.uuid4().hex[:12]
    filename = f'{cid}.pdf'
    step = {'step': 'Mail2Fax (אקסטרה מובייל)', 'from': sender, 'to': to, 'campaign_id': cid}
    try:
        import sendgrid
        from sendgrid.helpers.mail import Mail, Attachment, FileContent, FileName, FileType, Disposition, Email
        msg = Mail(from_email=Email(sender), to_emails=to, subject=cid,
                   plain_text_content=' ')
        msg.attachment = Attachment(FileContent(_b64.b64encode(pdf_bytes).decode('ascii')), FileName(filename),
                                    FileType('application/pdf'), Disposition('attachment'))
        resp = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY')).send(msg)
        step['http'] = resp.status_code
        if 200 <= resp.status_code < 300:
            log.info(f"Fax: נשלח במייל לאקסטרה מובייל ({to}), מזהה {cid}")
            return True, cid, None, step
        err = f'SendGrid החזיר {resp.status_code}'
    except Exception as e:
        err = str(getattr(e, 'body', '') or e)[:300]
    step['error'] = err
    log.error(f"Fax: שליחה במייל לאקסטרה מובייל נכשלה: {err}")
    return False, None, err, step


def send_pdf_fax(to_number, pdf_bytes, filename_hint='document.pdf', delivery_url_path='/api/fax-delivery-webhook',
                 return_details=False):
    """שולח PDF כפקס. אם בהגדרות נבחר 'exm' - קודם במייל דרך אקסטרה מובייל (_send_fax_via_exm),
    ורק אם זה נכשל - דרך ימות המשיח:
    דרך ראשית - זהה לאתר של ימות (שעובד): SendFax עם pdfFile=UPLOAD והקובץ בשדה fileToUpload.
    גיבוי (אם נדחה): העלאה ל-/fax_out ואז SendFax עם הנתיב.
    משמשת את _send_fax (תמלול), את routes/dictate.py (כתבי-יד/הגהות) ואת בדיקת הפקס בממשק.
    מחזיר dict: {'ok', 'campaign_id', 'error'} (+ 'steps' עם התשובות הגולמיות של ימות אם return_details)."""
    import uuid as _uuid
    steps = []

    def done(ok, campaign_id=None, error=None):
        out = {'ok': ok, 'campaign_id': campaign_id, 'error': error}
        if return_details:
            out['steps'] = steps
        return out

    try:
        yemot_token = os.environ.get('YEMOT_TOKEN')
        if not yemot_token:
            log.error("YEMOT_TOKEN not configured - cannot send fax")
            return done(False, error='YEMOT_TOKEN לא מוגדר')
        if not pdf_bytes or pdf_bytes[:4] != b'%PDF':
            return done(False, error='הקובץ לשליחה אינו PDF תקין')

        fax_number = _normalize_israeli_phone(to_number)
        safe_name = re.sub(r'[^A-Za-z0-9_.-]', '_', filename_hint or 'document.pdf') or 'document.pdf'
        if not safe_name.lower().endswith('.pdf'):
            safe_name += '.pdf'
        if not re.search(r'[A-Za-z0-9]', safe_name[:-4]):      # שם בעברית בלבד -> שם כללי
            safe_name = 'fax.pdf'

        # --- ספק ראשי: אקסטרה מובייל במייל (אם נבחר בהגדרות) ---
        # (בלי מעבר אוטומטי לימות - הקוד של ימות נשאר למטה, ונבחר רק אם בהגדרות נבחר 'yemot')
        if fax_provider() == 'exm':
            ok, cid, err, step = _send_fax_via_exm(fax_number, pdf_bytes)
            steps.append(step)
            return done(True, campaign_id=cid) if ok else done(False, error=f'שליחה לאקסטרה מובייל נכשלה: {err}')

        caller_id = os.environ.get('YEMOT_FAX_CALLER_ID', '')
        base_url = os.environ.get('APP_BASE_URL', '').rstrip('/')
        delivery_url = ''
        if base_url and delivery_url_path:
            wsecret = os.environ.get('WEBHOOK_SECRET', '')
            delivery_url = f'{base_url}{delivery_url_path}' + (f'?key={wsecret}' if wsecret else '')

        # --- דרך ראשית: בדיוק כמו אתר ימות (דף "שליחת פקס", שעובד) ---
        # בקשה אחת: pdfFile=UPLOAD והקובץ עצמו בשדה fileToUpload.
        data = {'token': yemot_token, 'phone': fax_number, 'pdfFile': 'UPLOAD'}
        if caller_id:
            data['callerId'] = caller_id
        if delivery_url:
            data['deliveryUrl'] = delivery_url
        response = requests.post('https://www.call2all.co.il/ym/api/SendFax', data=data,
                                 files={'fileToUpload': (safe_name, pdf_bytes, 'application/pdf')}, timeout=120)
        try:
            result = response.json()
        except ValueError:
            result = {'raw': response.text[:300]}
        steps.append({'step': 'SendFax (UPLOAD כמו באתר)', 'phone': fax_number,
                      'callerId': caller_id or '(ברירת מחדל של המערכת)', 'http': response.status_code, 'response': result})
        if str(result.get('responseStatus', '')).upper() == 'OK':
            campaign_id = result.get('CampaignId') or result.get('campaignId')
            log.info(f"Fax queued via Yemot (UPLOAD) to {fax_number}, CampaignId: {campaign_id}")
            return done(True, campaign_id=campaign_id)
        log.warning(f"Fax: שליחה ישירה (UPLOAD) נדחתה, מנסים העלאה לתיקייה: {result}")

        # --- גיבוי: שלב 1: העלאת ה-PDF למערכת בימות ---
        remote = f"{FAX_UPLOAD_FOLDER}/{_uuid.uuid4().hex[:12]}.pdf"
        up = requests.post('https://www.call2all.co.il/ym/api/UploadFile',
                           data={'token': yemot_token, 'path': f'ivr2:{remote}', 'convertAudio': 0},
                           files={'file': (remote.rsplit('/', 1)[-1], pdf_bytes, 'application/pdf')}, timeout=120)
        try:
            up_json = up.json()
        except ValueError:
            up_json = {'raw': up.text[:300]}
        steps.append({'step': 'UploadFile', 'path': f'ivr2:{remote}', 'http': up.status_code, 'response': up_json})
        if up.status_code != 200 or str(up_json.get('responseStatus', '')).upper() != 'OK':
            log.error(f"Fax: העלאת ה-PDF לימות נכשלה: {up_json}")
            return done(False, error=f'העלאת ה-PDF לימות נכשלה: {str(up_json)[:300]}')
        # הנתיב לשליחה: בדיוק המקום שאליו העלינו (ימות מחזירים את הנתיב בכתיב פנימי "ivr/..."
        # שאסור להעתיק כמו שהוא). אם ימות עונים "הקובץ לא נמצא" - מנסים את צורות הכתיבה האחרות.
        returned = str(up_json.get('path') or '')
        candidates = [f'ivr2:{remote}', f'ivr2:{remote.lstrip("/")}']
        if returned.startswith('ivr/'):
            candidates.append('ivr2:/' + returned[4:])
        candidates.append(returned)

        # --- שלב 2: שליחת הפקס מהקובץ שבמערכת ---
        result = {}
        response = None
        for uploaded_path in [c for i, c in enumerate(candidates) if c and c not in candidates[:i]]:
            data = {'token': yemot_token, 'pdfFile': uploaded_path, 'phone': fax_number}
            if caller_id:
                data['callerId'] = caller_id
            if delivery_url:
                data['deliveryUrl'] = delivery_url
            response = requests.post('https://www.call2all.co.il/ym/api/SendFax', data=data, timeout=120)
            try:
                result = response.json()
            except ValueError:
                result = {'raw': response.text[:300]}
            steps.append({'step': 'SendFax', 'pdfFile': uploaded_path, 'phone': fax_number,
                          'callerId': caller_id or '(ברירת מחדל של המערכת)', 'http': response.status_code, 'response': result})
            if 'לא נמצא' not in str(result.get('message', '')):
                break

        if str(result.get('responseStatus', '')).upper() == 'OK':
            campaign_id = result.get('CampaignId') or result.get('campaignId')
            log.info(f"Fax queued via Yemot to {fax_number} (file {uploaded_path}), CampaignId: {campaign_id}")
            return done(True, campaign_id=campaign_id)
        log.error(f"Yemot SendFax failed: {result}")
        return done(False, error=str(result)[:500])

    except Exception as e:
        log.error(f"Fax error: {e}")
        return done(False, error=str(e)[:500])


def _send_fax(to_number, transcript_fixed, customer, duration_seconds, call_id=None):
    """
    שולח את התמלול כפקס - בונה PDF מהתמלול (_build_pdf_for_fax) ושולח
    אותו עם send_pdf_fax, ואז מעדכן את סטטוס הפקס על ה-Recording (שדות
    fax_campaign_id/fax_status, ראה _save_fax_campaign/_update_fax_status
    למטה) - אותה התנהגות בדיוק כמו לפני הפיצול ל-send_pdf_fax הכללי.
    """
    try:
        name = customer.name if hasattr(customer, 'name') and customer.name else customer.phone if customer else ''
        minutes = duration_seconds // 60
        seconds = duration_seconds % 60
        duration_str = f"{minutes}:{seconds:02d}"

        pdf_bytes = _build_pdf_for_fax(name, duration_str, transcript_fixed)
        if not pdf_bytes:
            log.error("Failed to build PDF for fax")
            if call_id:
                _update_fax_status(call_id, status='error', note='בניית ה-PDF נכשלה')
            return

        result = send_pdf_fax(to_number, pdf_bytes, filename_hint=f'transcript_{call_id or "fax"}.pdf')
        if result['ok']:
            if call_id and result['campaign_id']:
                _save_fax_campaign(call_id, result['campaign_id'])
        else:
            if call_id:
                _update_fax_status(call_id, status='error', note=result['error'] or '')

    except Exception as e:
        log.error(f"Fax error: {e}")
        if call_id:
            _update_fax_status(call_id, status='error', note=str(e)[:500])


def _save_fax_campaign(call_id, campaign_id):
    from app import app, db
    from models import Recording
    with app.app_context():
        try:
            db.session.remove()
            rec = Recording.query.filter_by(call_id=call_id).first()
            if rec:
                rec.fax_campaign_id = campaign_id
                rec.fax_status = 'sent'
                db.session.commit()
        except Exception as e:
            log.error(f"_save_fax_campaign error: {e}")


def _update_fax_status(call_id, status, note=''):
    from app import app, db
    from models import Recording
    with app.app_context():
        try:
            db.session.remove()
            rec = Recording.query.filter_by(call_id=call_id).first()
            if rec:
                rec.fax_status = status
                if note:
                    rec.fax_status_note = note
                db.session.commit()
        except Exception as e:
            log.error(f"_update_fax_status error: {e}")


_EXM_FAIL_WORDS = ('לא התקבל', 'לא נשלח', 'נכשל', 'כישלון', 'לא הצליח', 'לא הגיב', 'מנותק', 'תפוס', 'אין מענה',
                   'שגיאה', 'failed', 'failure', 'error', 'busy', 'no answer', 'not delivered', 'unsuccessful')
_EXM_OK_WORDS = ('בהצלחה', 'התקבל', 'נשלח', 'נמסר', 'success', 'delivered', 'sent')


def _digits_only(col):
    """עמודת טלפון בלי מקפים/רווחים - כדי ש-02-1234567 יתאים ל-021234567."""
    from sqlalchemy import func
    return func.replace(func.replace(col, '-', ''), ' ', '')


def handle_exm_fax_report(sender, subject, body):
    """תשובה מאקסטרה מובייל על פקס ששלחנו במייל: מעדכן את סטטוס הפקס של ההקלטה
    (או כתב-היד/ההגהה) - 'delivered' אם הצליח, 'failed' אם לא - כדי שבכרטיס הלקוח
    יופיע מה קרה באמת. השיוך לפי מזהה EXM-... (בנושא/בשם הקובץ ששלחנו), ואם הוא
    לא מופיע בתשובה - לפי מספר הפקס, לפקס האחרון ששלחנו אליו ועדיין ממתין לאישור.
    מחזיר את הסטטוס שנקבע (או None)."""
    from app import app, db
    from models import Recording, ManuscriptPage, ProofingRound
    text = f'{subject or ""}\n{body or ""}'
    low = text.lower()
    if any(w in low for w in _EXM_FAIL_WORDS):
        status = 'failed'
    elif any(w in low for w in _EXM_OK_WORDS):
        status = 'delivered'
    else:
        status = None
    note = re.sub(r'\s+', ' ', text).strip()[:300]
    m = re.search(r'EXM-[0-9a-f]{12}', text)
    with app.app_context():
        try:
            rec = None
            if m:
                cid = m.group(0)
                for model in (Recording, ManuscriptPage, ProofingRound):
                    rec = model.query.filter_by(fax_campaign_id=cid).first()
                    if rec:
                        break
            if rec is None:     # לפי מספר הפקס שמופיע בתשובה
                from datetime import datetime as _dt, timedelta as _td
                since = _dt.utcnow() - _td(days=3)
                for num in dict.fromkeys(re.findall(r'0\d{8,9}', re.sub(r'(?<=\d)-(?=\d)', '', text))):
                    rec = (Recording.query.filter(Recording.fax_campaign_id.like('EXM-%'),
                                                  Recording.fax_status == 'sent',
                                                  _digits_only(Recording.delivered_to).contains(num),
                                                  Recording.created_at >= since)
                           .order_by(Recording.id.desc()).first())
                    if rec:
                        break
            if rec is None:
                log.warning(f"Fax (אקסטרה מובייל): לא נמצאה הקלטה לתשובה: {note!r}")
                return status
            if status:
                rec.fax_status = status
            rec.fax_status_note = note
            db.session.commit()
            log.info(f"Fax (אקסטרה מובייל): {rec.__class__.__name__}#{rec.id} {rec.fax_campaign_id} -> {status}")
        except Exception as e:
            db.session.rollback()
            log.error(f"handle_exm_fax_report error: {e}")
    return status


def handle_fax_delivery_webhook(data):
    """
    מטפל ב-callback של deliveryUrl מימות המשיח עבור SendFax.
    מעדכן את סטטוס הפקס של ההקלטה המתאימה (לפי CampaignId) כדי שיוצג בממשק הניהול.

    שדות אפשריים מימות:
    - CampaignId
    - Delivery: Answer / NoAnswer / End
    - DIALSTATUS (אם Delivery=NoAnswer)
    - status (אם Delivery=End) - SUCCESS במקרה של מסירה מוצלחת
    """
    from app import app, db
    from models import Recording, ManuscriptPage, ProofingRound

    campaign_id = data.get('CampaignId', '')
    delivery = data.get('Delivery', '')
    end_status = data.get('status', '')
    dial_status = data.get('DIALSTATUS', '')

    if not campaign_id:
        return

    with app.app_context():
        try:   # פקס בדיקה מההגדרות - שומרים את דוח המסירה כדי שיוצג שם
            import json as _json
            from models import Settings as _S
            row = _S.query.filter_by(key='fax_test_last').first()
            last = _json.loads(row.value) if row and row.value else {}
            if last.get('campaign_id') == campaign_id:
                rep = _S.query.filter_by(key='fax_test_report').first() or _S(key='fax_test_report')
                rep.value = _json.dumps({'campaign_id': campaign_id, 'report': data}, ensure_ascii=False)[:490]
                db.session.add(rep)
                db.session.commit()
        except Exception as e:
            log.warning(f'fax test report save failed: {e}')
            db.session.rollback()

    with app.app_context():
        try:
            db.session.remove()
            # CampaignId מ-ימות ייחודי גלובלית (לא תלוי טבלה) - שולחים דרך
            # אותה send_pdf_fax גם עבור תמלול שיחה רגיל (Recording) וגם
            # עבור כתבי-יד/הגהות (ManuscriptPage/ProofingRound), אז מחפשים
            # בשלוש הטבלאות לפי סדר הסבירות.
            rec = Recording.query.filter_by(fax_campaign_id=campaign_id).first()
            if not rec:
                rec = ManuscriptPage.query.filter_by(fax_campaign_id=campaign_id).first()
            if not rec:
                rec = ProofingRound.query.filter_by(fax_campaign_id=campaign_id).first()
            if not rec:
                log.warning(f"Fax delivery webhook: no recording/manuscript/proofing-round for CampaignId {campaign_id}")
                return

            if delivery == 'Answer':
                rec.fax_status = 'sending'
            elif delivery == 'NoAnswer':
                rec.fax_status = 'no_answer'
                rec.fax_status_note = dial_status
            elif delivery == 'End':
                if end_status == 'SUCCESS':
                    rec.fax_status = 'delivered'
                else:
                    rec.fax_status = 'failed'
                    rec.fax_status_note = end_status

            db.session.commit()
            log.info(f"Fax status updated for CampaignId {campaign_id}: {rec.fax_status}")

        except Exception as e:
            log.error(f"handle_fax_delivery_webhook error: {e}")


def transcript_email(customer, transcript, rec_url, duration_str, source_filename, is_premium, word_name, today, name,
                     summary=None, summary_note=''):
    """(נושא, HTML) של מייל התמלול - לפי הנוסח בדף "נוסחי מיילים" (services/email_templates, transcript):
    כרטיס Word בולט, כפתור להורדת ההקלטה, ותוכן התמלול בתיבה שנפתחת בריחוף העכבר (services/email_layout)."""
    from services import email_layout as L
    from services import email_templates as ET
    from services import ai_summary as AS
    blocks = {'סוג_תמלול': L.badge(is_premium), 'קובץ_וורד': L.attachment_box(word_name),
              'כפתור_הקלטה': L.recording_button(rec_url) if (not source_filename and rec_url) else '',
              'תמלול': L.transcript_box(transcript),
              'סיכום': (AS.to_html(summary) if summary else AS.note_html(summary_note))}
    if blocks['סיכום'] and '[[סיכום]]' not in ET.current('transcript')[1]:
        blocks['תמלול'] = blocks['סיכום'] + blocks['תמלול']   # נוסח שנערך לפני שהיה סיכום - בכל זאת מופיע
    vars_ = {'שם': name, 'שם_פרטי': ET.first_name(customer), 'טלפון': getattr(customer, 'phone', '') or '',
             'קובץ': source_filename or '', 'כותרת': source_filename or name, 'תאריך': today, 'משך': duration_str,
             'דקות': duration_str.split(':')[0],
             'פרטים': (f'{source_filename} · ' if source_filename else '') + f'{today} · משך {duration_str} דקות'}
    return ET.mail('transcript', vars_, blocks, phone=getattr(customer, 'phone', None), document=True)


def _send_email(to, transcript, customer, rec_url, duration_seconds, source_filename=None, is_premium=False,
                summary=None, summary_note=''):
    if _is_system_inbound_address(to):
        log.error(f"חסימת שליחת מייל תמלול לכתובת המערכת עצמה ({to}) - מניעת לולאה")
        return
    try:
        import sendgrid, base64
        from sendgrid.helpers.mail import Mail, Attachment, FileContent, FileName, FileType, Disposition, Email

        name = customer.name if hasattr(customer, 'name') and customer.name else customer.phone if customer else ''
        minutes = duration_seconds // 60
        seconds = duration_seconds % 60
        duration_str = f"{minutes}:{seconds:02d}"

        # אם ההקלטה התקבלה במייל - הכותרת היא שם הקובץ שנשלח, ולא נכלל קישור להורדת ההקלטה
        title = source_filename if source_filename else 'תמלול שיחה'

        # תלמיד של מוסד שהגדיר מיתוג (לוגו / שם לכותרת) - הקובץ יוצא עם כותרת המוסד, כמו באזור המוסד
        brand = None
        try:
            inst = customer.institution if getattr(customer, 'institution_id', None) else None
            if inst and (inst.logo_mime or inst.brand_title or inst.brand_subtitle):
                from services.portal_docx import brand_of
                brand = brand_of(inst)
        except Exception:
            log.exception('Word: טעינת מיתוג המוסד נכשלה')
        word_bytes = _build_word_doc(name, duration_str, transcript, title=title, brand=brand, summary=summary)
        word_b64 = base64.b64encode(word_bytes).decode('utf-8')

        from html import escape as _esc
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI
        from services import email_layout as L
        today = _dt.now(_ZI('Asia/Jerusalem')).strftime('%d/%m/%Y')
        first_name = (customer.name or '').split()[0] if customer is not None and getattr(customer, 'name', None) else ''
        word_name = f'תמלול_{name}.docx'
        subject, html = transcript_email(customer, transcript, rec_url, duration_str, source_filename, is_premium,
                                         word_name, today, name, summary=summary, summary_note=summary_note)

        sg = sendgrid.SendGridAPIClient(api_key=os.environ.get('SENDGRID_API_KEY'))
        message = Mail(
            from_email=Email(os.environ.get('SENDGRID_FROM_EMAIL', os.environ.get('GMAIL_USER', '')), 'תמלול פון'),
            to_emails=to,
            subject=subject,
            html_content=html
        )
        message.attachment = Attachment(
            FileContent(word_b64),
            FileName(word_name),
            FileType('application/vnd.openxmlformats-officedocument.wordprocessingml.document'),
            Disposition('attachment')
        )
        sg.send(message)
        log.info(f"Email sent to {to}")
    except Exception as e:
        log.error(f"Email error: {e}")
