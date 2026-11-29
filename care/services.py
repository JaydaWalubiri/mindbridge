"""Small, testable interfaces between WhatsApp and the care database."""
import base64
import hmac
import json
import re
from hashlib import sha256
from urllib.request import Request, urlopen
from datetime import date, timedelta
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from .models import InboundMessage, Keyword, MoodEntry, OutboundMessage, Participant, RiskAlert, Session, SessionRequest, WeeklyCheckIn
from .model_ports import classify_note, generate_response
from .response_policy import normalise, route, scripted_reply, select_language

CONSENT = ("Welcome to MindBridge! Karibu — I'm here to listen, check in on how you're doing, and connect you with a caring counsellor whenever you need one. "
           "To help us support you, is it okay if we save your check-ins for your counsellor? Reply 'I agree' to get started, or 'Not now'.")
WELCOME = "Sema! How are you feeling today? Reply with a number from 1 to 5 — 1 ni very low, 5 ni poa kabisa."
AFTER_MOOD = ("Thank you for checking in. Would you like to share more about how things have been going? "
              "Just write to me — I am here to listen and assist where I can.")
SUPPORT = ("Thanks for reaching out — I've shared this with your counsellor so they can check in on you too. "
           "If you are in immediate danger right now, please reach out to a trusted adult or call Kenya emergency services on 999 or 112.")


def valid_turn_signature(body, signature):
    secret = settings.TURN_WEBHOOK_SECRET
    if not secret or not signature:
        return False
    expected = base64.b64encode(hmac.new(secret.encode(), body, sha256).digest()).decode()
    return hmac.compare_digest(expected, signature.strip())


def send_turn_payload(payload):
    """Return Turn's accepted message ID; raise on a failed HTTP request."""
    if not settings.TURN_API_TOKEN:
        raise RuntimeError("TURN_API_TOKEN is not configured")
    payload = json.dumps(payload).encode()
    req = Request("https://whatsapp.turn.io/v1/messages", data=payload, headers={
        "Authorization": f"Bearer {settings.TURN_API_TOKEN}", "Content-Type": "application/json",
    }, method="POST")
    with urlopen(req, timeout=8) as response:
        result = json.load(response)
        return result.get("messages", [{}])[0].get("id", "")


_green_http = None


def _get_green_http():
    global _green_http
    if _green_http is None:
        import urllib3
        _green_http = urllib3.PoolManager(
            maxsize=8,
            timeout=urllib3.Timeout(connect=6.0, read=12.0),
            retries=urllib3.Retry(total=2, connect=2, read=1, backoff_factor=0.3),
        )
    return _green_http


def _resolve_green_host(host, instance_id):
    host = (host or "https://api.green-api.com").strip().rstrip("/")
    inst = str(instance_id or "").strip()
    if host == "https://api.green-api.com" and len(inst) >= 4 and inst[:4].isdigit():
        return f"https://{inst[:4]}.api.green-api.com"
    return host


def send_green_api_message(chat_id, message_text):
    """Send WhatsApp message via GREEN-API REST endpoint with persistent TLS pooling and retry."""
    instance_id = getattr(settings, "GREEN_API_INSTANCE_ID", "")
    api_token = getattr(settings, "GREEN_API_TOKEN_INSTANCE", "")
    host = _resolve_green_host(getattr(settings, "GREEN_API_HOST", "https://api.green-api.com"), instance_id)
    if not instance_id or not api_token:
        return None

    chat_id = str(chat_id).strip()
    if "@" not in chat_id:
        chat_id = f"{chat_id}@c.us"

    url = f"{host}/waInstance{instance_id}/sendMessage/{api_token}"
    payload = json.dumps({"chatId": chat_id, "message": message_text}).encode("utf-8")
    try:
        resp = _get_green_http().request(
            "POST",
            url,
            body=payload,
            headers={"Content-Type": "application/json", "User-Agent": "MindBridge/1.0"},
        )
        if resp.status == 200:
            result = json.loads(resp.data.decode("utf-8"))
            return result.get("idMessage") or "sent"
    except Exception:
        pass
    try:
        req = Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "MindBridge/1.0"},
            method="POST"
        )
        with urlopen(req, timeout=12) as response:
            result = json.load(response)
            return result.get("idMessage") or "sent"
    except Exception:
        return None


def text_payload(wa_id, body, buttons=()):
    if buttons:
        return {"to": wa_id, "type": "interactive", "interactive": {
            "type": "button", "body": {"text": body}, "action": {"buttons": [
                {"type": "reply", "reply": {"id": key, "title": title}}
                for key, title in buttons[:3]]}}}
    return {"to": wa_id, "type": "text", "text": {"body": body}}


def queue_reply(incoming, buttons=()):
    if incoming.participant.is_simulated or not (incoming.reply or "").strip():
        return None
    return OutboundMessage.objects.get_or_create(
        dedupe_key=f"reply:{incoming.external_id}", defaults={"participant": incoming.participant,
        "inbound": incoming, "payload": text_payload(incoming.participant.wa_id, incoming.reply, buttons)})[0]


def template_payload(wa_id, name, language="en"):
    return {"to": wa_id, "type": "template", "template": {
        "namespace": settings.TURN_TEMPLATE_NAMESPACE, "name": name,
        "language": {"code": language, "policy": "deterministic"}, "components": []}}


def queue_template(participant, name, key):
    if not (not participant.is_simulated and participant.consented and participant.wa_id and name and settings.TURN_TEMPLATE_NAMESPACE):
        return None
    return OutboundMessage.objects.get_or_create(dedupe_key=key, defaults={
        "participant": participant, "payload": template_payload(participant.wa_id, name,
                                                                   settings.TURN_TEMPLATE_LANGUAGE)})[0]


def queue_session_confirmation(session):
    person = session.participant
    if person.is_simulated or not person.consented or not person.wa_id:
        return None
    when = timezone.localtime(session.starts_at).strftime("%d %b %Y at %H:%M")
    c_name = (session.counsellor.get_full_name() or session.counsellor.username).strip() if session.counsellor_id else ""
    who = f" with Counsellor {c_name}" if c_name else ""
    msg = (f"Your MindBridge session{who} is scheduled for {when} EAT. "
           "Reply here if you need to change it.")
    key = f"session:{session.pk}"
    if person.last_inbound_at and person.last_inbound_at >= timezone.now() - timedelta(hours=23):
        payload = text_payload(person.wa_id, msg)
    elif settings.TURN_SESSION_TEMPLATE_NAME and settings.TURN_TEMPLATE_NAMESPACE:
        payload = template_payload(person.wa_id, settings.TURN_SESSION_TEMPLATE_NAME,
                                   settings.TURN_TEMPLATE_LANGUAGE)
        payload["template"]["components"] = [{"type": "body", "parameters": [
            {"type": "text", "text": when}]}]
    elif getattr(settings, "GREEN_API_INSTANCE_ID", "") and getattr(settings, "GREEN_API_TOKEN_INSTANCE", ""):
        payload = text_payload(person.wa_id, msg)
    else:
        return None
    return OutboundMessage.objects.get_or_create(dedupe_key=key, defaults={
        "participant": person, "payload": payload})[0]


def queue_session_reminder(session, reminder_type="24h"):
    person = session.participant
    if person.is_simulated or not person.consented or not person.wa_id or session.status != "scheduled":
        return None
    when = timezone.localtime(session.starts_at).strftime("%d %b %Y at %H:%M")
    c_name = (session.counsellor.get_full_name() or session.counsellor.username).strip() if session.counsellor_id else ""
    who = f" with Counsellor {c_name}" if c_name else ""
    key = f"session_reminder_{reminder_type}:{session.pk}"
    if OutboundMessage.objects.filter(dedupe_key=key).exists():
        return None

    if reminder_type == "24h":
        msg = f"Reminder: Your MindBridge session{who} is scheduled for tomorrow at {when} EAT. Reply here if you need to reschedule."
    else:
        msg = f"Reminder: Your MindBridge session{who} is starting soon ({when} EAT). Reply here if you are ready or need to talk."

    if person.last_inbound_at and person.last_inbound_at >= timezone.now() - timedelta(hours=23):
        payload = text_payload(person.wa_id, msg)
    elif settings.TURN_SESSION_TEMPLATE_NAME and settings.TURN_TEMPLATE_NAMESPACE:
        payload = template_payload(person.wa_id, settings.TURN_SESSION_TEMPLATE_NAME,
                                   settings.TURN_TEMPLATE_LANGUAGE)
        payload["template"]["components"] = [{"type": "body", "parameters": [
            {"type": "text", "text": msg}]}]
    elif getattr(settings, "GREEN_API_INSTANCE_ID", "") and getattr(settings, "GREEN_API_TOKEN_INSTANCE", ""):
        payload = text_payload(person.wa_id, msg)
    else:
        return None
    return OutboundMessage.objects.get_or_create(dedupe_key=key, defaults={
        "participant": person, "payload": payload})[0]


def run_session_reminders(now=None):
    """Scan upcoming scheduled sessions and queue 24-hour and 2-hour reminders."""
    now = now or timezone.now()
    queued = 0
    upcoming_24h = Session.objects.filter(
        status="scheduled",
        starts_at__gte=now + timedelta(hours=20),
        starts_at__lte=now + timedelta(hours=26)
    ).select_related("participant")
    for s in upcoming_24h:
        if queue_session_reminder(s, "24h"):
            queued += 1

    upcoming_2h = Session.objects.filter(
        status="scheduled",
        starts_at__gte=now + timedelta(minutes=30),
        starts_at__lte=now + timedelta(hours=2, minutes=30)
    ).select_related("participant")
    for s in upcoming_2h:
        if queue_session_reminder(s, "2h"):
            queued += 1

    return queued


def deliver_due(limit=50):
    """Run from a separate worker, never from the inbound webhook request."""
    count = 0
    due = list(OutboundMessage.objects.filter(status="pending", next_attempt_at__lte=timezone.now())
               .values_list("pk", flat=True)[:limit])
    for pk in due:
        with transaction.atomic():
            item = OutboundMessage.objects.select_for_update().select_related("participant").get(pk=pk)
            if item.status != "pending" or item.next_attempt_at > timezone.now():
                continue
            # Consent may be withdrawn after a weekly reminder was queued.
            if item.participant.is_simulated or (not item.inbound_id and not item.participant.consented):
                item.status = "cancelled"
                item.save(update_fields=["status"])
                continue
            if item.recipient_counsellor_id:
                from .models import CounsellorProfile
                profile = CounsellorProfile.objects.filter(user_id=item.recipient_counsellor_id,
                    user__is_active=True, notification_opt_in=True).first()
                if not profile or profile.whatsapp_number != item.payload.get("to"):
                    item.status = "cancelled"
                    item.save(update_fields=["status"])
                    continue
            if settings.TURN_API_TOKEN:
                try:
                    provider_id = send_turn_payload(item.payload)
                    if not provider_id:
                        raise ValueError("Turn did not return a message ID")
                except (OSError, ValueError, RuntimeError) as error:
                    item.attempts += 1
                    item.last_error = type(error).__name__
                    item.status = "failed" if item.attempts >= 5 else "pending"
                    item.next_attempt_at = timezone.now() + timedelta(minutes=min(60, 2 ** item.attempts))
                    item.save(update_fields=["attempts", "last_error", "status", "next_attempt_at"])
                    continue
                item.status = "sent"
                item.sent_at = timezone.now()
                item.provider_message_id = provider_id
                item.attempts += 1
                item.save(update_fields=["status", "sent_at", "provider_message_id", "attempts"])
                if item.inbound_id:
                    InboundMessage.objects.filter(pk=item.inbound_id).update(delivered=True)
                count += 1
            elif getattr(settings, "GREEN_API_INSTANCE_ID", "") and getattr(settings, "GREEN_API_TOKEN_INSTANCE", ""):
                try:
                    to_wa = item.payload.get("to")
                    text_body = ""
                    if "text" in item.payload and isinstance(item.payload["text"], dict):
                        text_body = item.payload["text"].get("body", "")
                    elif "interactive" in item.payload:
                        text_body = item.payload["interactive"].get("body", {}).get("text", "")
                        btns = item.payload["interactive"].get("action", {}).get("buttons", [])
                        if btns:
                            btn_lines = [f"- {b.get('reply', {}).get('title', '')}" for b in btns if b.get('reply', {}).get('title')]
                            if btn_lines:
                                text_body = f"{text_body}\n\n" + "\n".join(btn_lines)
                    elif "template" in item.payload:
                        comps = item.payload["template"].get("components") or []
                        params = comps[0].get("parameters", []) if comps and isinstance(comps[0], dict) else []
                        param_text = params[0].get("text", "") if params and isinstance(params[0], dict) else ""
                        if param_text and "Reminder:" in param_text:
                            text_body = param_text
                        elif param_text:
                            text_body = f"Your MindBridge session is scheduled for {param_text}. Reply here if you need to change it."
                        else:
                            text_body = f"[MindBridge Notice]: {item.payload['template'].get('name', 'Notification')}"

                    if not to_wa or not text_body:
                        continue
                    if "\n\n*" in text_body and ("999" in text_body or "112" in text_body):
                        p1, p2 = text_body.split("\n\n*", 1)
                        first_id = send_green_api_message(to_wa, p1.strip())
                        second_id = send_green_api_message(to_wa, "*" + p2.strip())
                        provider_id = second_id or first_id
                    else:
                        provider_id = send_green_api_message(to_wa, text_body)
                    if not provider_id:
                        raise ValueError("Green API did not return a message ID")
                except (OSError, ValueError, RuntimeError) as error:
                    item.attempts += 1
                    item.last_error = type(error).__name__
                    item.status = "failed" if item.attempts >= 5 else "pending"
                    item.next_attempt_at = timezone.now() + timedelta(minutes=min(60, 2 ** item.attempts))
                    item.save(update_fields=["attempts", "last_error", "status", "next_attempt_at"])
                    continue
                item.status = "sent"
                item.sent_at = timezone.now()
                item.provider_message_id = provider_id
                item.attempts += 1
                item.save(update_fields=["status", "sent_at", "provider_message_id", "attempts"])
                if item.inbound_id:
                    InboundMessage.objects.filter(pk=item.inbound_id).update(delivered=True)
                count += 1
            else:
                continue
    return count


def queue_weekly_checkin_prompt(participant, key):
    if participant.is_simulated or not participant.consented or not participant.wa_id:
        return None
    if settings.TURN_CHECKIN_TEMPLATE_NAME and settings.TURN_TEMPLATE_NAMESPACE:
        return queue_template(participant, settings.TURN_CHECKIN_TEMPLATE_NAME, key)
    if getattr(settings, "GREEN_API_INSTANCE_ID", "") and getattr(settings, "GREEN_API_TOKEN_INSTANCE", ""):
        name_part = f" {participant.display_name}" if participant.display_name else ""
        msg = (
            f"Sema{name_part}! It's time for your weekly MindBridge check-in. "
            "How have you been feeling this week? Reply with a number from 1 to 5 — 1 ni very low, 5 ni poa kabisa."
        )
        participant.flow_state = "mood"
        participant.save(update_fields=["flow_state"])
        return OutboundMessage.objects.get_or_create(
            dedupe_key=key,
            defaults={"participant": participant, "payload": text_payload(participant.wa_id, msg)},
        )[0]
    return None


def run_weekly_checkins(today=None, force_prompt=False):
    """Idempotent weekly cycle; called daily in the configured Nairobi timezone."""
    today = today or timezone.localdate()
    week = today - timedelta(days=today.weekday())
    created = missed = 0
    for person in Participant.objects.filter(consented=True, onboarding_complete=True, is_simulated=False, deletion_requested_at__isnull=True, wa_id__isnull=False):
        # Older opted-in rows have no consent timestamp; do not invent missed history.
        start = timezone.localtime(person.consented_at).date() if person.consented_at else week
        first_week = start - timedelta(days=start.weekday())
        current = first_week
        while current <= week:
            cycle, new = WeeklyCheckIn.objects.get_or_create(participant=person, week_start=current)
            created += int(new)
            # Evaluate completed weeks, and reflect an early response in the current week.
            has_mood = person.moods.filter(recorded_at__date__gte=current,
                                           recorded_at__date__lt=current + timedelta(days=7)).exists()
            state = "completed" if has_mood else ("missed" if current < week else "pending")
            if cycle.status != state:
                cycle.status = state
                cycle.save(update_fields=["status"])
                missed += int(state == "missed")
            current += timedelta(days=7)
        from .risk import missed_checkin_signal
        signal = missed_checkin_signal(person, week)
        if signal and not person.alerts.filter(reason=signal[1], created_at__date__gte=week).exists():
            from .workflows import create_alert
            create_alert(person, *signal)
        # Send the automatic weekly check-in prompt on Mondays (or when force_prompt=True for demonstration).
        if (today == week or force_prompt) and (force_prompt or not person.moods.filter(recorded_at__date__gte=week).exists()):
            key = f"weekly:{person.pk}:{week}:forced:{timezone.now().strftime('%H%M%S')}" if force_prompt else f"weekly:{person.pk}:{week}"
            queue_weekly_checkin_prompt(person, key)
    return created, missed



def risk_signals(participant, text=""):
    from .risk import assess
    return assess(participant, text)


def _wants_counsellor_booking(participant, command_text, raw_text):
    """Detect explicit or conversational requests to book/speak with a counsellor."""
    cmd = (command_text or "").strip().casefold()
    if cmd in (
        "counsellor", "counselor", "talk to a counsellor", "talk to counsellor",
        "session", "book", "book session", "book a session", "book counsellor",
        "book counselor", "book appointment", "book meeting", "appointment",
        "meeting", "mshauri", "nataka mshauri", "nahitaji mshauri", "nataka kubook",
    ):
        return True
    val = normalise(raw_text or "")
    # Do not trigger booking slots when someone is expressing worry about not having money to pay a counsellor
    if re.search(r"\b(?:sina\s+pesa|no\s+money|can't\s+afford|cannot\s+afford|kulipa|pay)\b", val):
        return False
    if re.search(
        r"\b(?:book|bookia|nibookie|schedule|panga|niunganishe|nikuunganishe|unganisha|"
        r"nataka\s+(?:kuongea|kuzungumza|kubonga|kuonana)\s+na|"
        r"ningependa\s+(?:kuongea|kuzungumza|kubonga|kuonana)\s+na|"
        r"naomba\s+(?:kuongea|kuzungumza|kubonga|kuonana)\s+na|"
        r"(?:i\s+)?(?:want|need|would\s+like)\s+(?:to\s+)?(?:talk|speak|book|see|meet|connect)|"
        r"can\s+i\s+(?:talk|speak|book|see|meet)|nipee|naomba|nahitaji|nataka)\b.{0,35}\b"
        r"(?:counsellor|counselor|mshauri|session|appointment|meeting|kikao|someone\s+to\s+talk\s+to|human|professional)\b",
        val,
    ):
        return True
    if re.search(
        r"\b(?:book\s+(?:a\s+)?(?:session|appointment|meeting|slot|time)|"
        r"nataka\s+kubook|nibookie\s+session|panga\s+(?:session|meeting|kikao)|"
        r"talk\s+to\s+(?:a\s+)?(?:counsellor|counselor|mshauri|human))\b",
        val,
    ):
        return True
    # Also check if the immediately preceding assistant message offered a counsellor session and the user said Yes/Sawa/Ndio
    if len(val.split()) <= 7 and re.match(
        r"^(?:yes|yeah|yep|ndio|ndiyo|sawa|eeh|eh|sure|okay|ok|please|tafadhali|nataka|ningependa|tuongee|tupange|haya)\b",
        val,
    ):
        last_msg = participant.inbound_messages.exclude(reply="").order_by("-received_at").first()
        if last_msg and re.search(r"\b(?:counsellor|counselor|mshauri|session|appointment|available\s+times)\b", last_msg.reply or "", re.I):
            return True
    return False


def extract_mood_score(command_text, raw_text):
    """Extract mood score (1-5) from button keys, digits, or formatted emoji strings."""
    cmd = (command_text or "").strip().casefold()
    raw = (raw_text or "").strip()
    if cmd in ("mood_1", "mood_2", "mood_3", "mood_4", "mood_5"):
        return int(cmd[-1])
    if cmd in ("1", "2", "3", "4", "5"):
        return int(cmd)
    m = re.match(r"^(?:mood\s*)?([1-5])(?:\s*[\-—:]?\s*[\U00010000-\U0010ffff\s]*)$", raw, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def parse_date_of_birth(raw_text, today=None):
    """Parse a date of birth string into (dob, calculated_age, status)."""
    today = today or timezone.localdate()
    val = (raw_text or "").strip()
    if re.fullmatch(r"\d{1,3}", val):
        return None, None, "raw_age"

    day = month = year = None
    m_dmy = re.fullmatch(r"(\d{1,2})[/\-\.\s]+(\d{1,2})[/\-\.\s]+(\d{4})", val)
    if m_dmy:
        day, month, year = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
        if month > 12 and day <= 12:
            day, month = month, day
    else:
        m_ymd = re.fullmatch(r"(\d{4})[/\-\.\s]+(\d{1,2})[/\-\.\s]+(\d{1,2})", val)
        if m_ymd:
            year, month, day = int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3))
        else:
            m_text_dmy = re.fullmatch(
                r"(\d{1,2})(?:st|nd|rd|th)?[\s,\-]+([a-zA-Z]+)[\s,\-]+(\d{4})", val
            )
            m_text_mdy = re.fullmatch(
                r"([a-zA-Z]+)[\s,\-]+(\d{1,2})(?:st|nd|rd|th)?[\s,\-]+(\d{4})", val
            )
            if m_text_dmy:
                day = int(m_text_dmy.group(1))
                month = _MONTHS.get(m_text_dmy.group(2).casefold())
                year = int(m_text_dmy.group(3))
            elif m_text_mdy:
                month = _MONTHS.get(m_text_mdy.group(1).casefold())
                day = int(m_text_mdy.group(2))
                year = int(m_text_mdy.group(3))

    if not (day and month and year):
        return None, None, "invalid_date"

    try:
        dob = date(year, month, day)
    except ValueError:
        return None, None, "invalid_date"

    if dob > today or year < 1900:
        return None, None, "invalid_date"

    age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    return dob, age, "ok"

def process_message(participant, body, external_id):
    """Persistent conversation used by Turn.io and by the staff-only local test chat."""
    from .workflows import assign_counsellor, create_alert, slot_prompt, select_booking
    from .risk import assess
    with transaction.atomic():
        participant = Participant.objects.select_for_update().get(pk=participant.pk)
        existing = InboundMessage.objects.filter(external_id=external_id).first()
        if existing:
            return existing, False
        text = body.strip()[:4000]
        incoming = InboundMessage.objects.create(external_id=external_id, participant=participant, body=text)
        command = text.casefold()
        command = {"consent_yes": "i agree", "consent_no": "not now", "request_session": "session",
                   "checkin": "check in", "pause": "pause", "minor_yes": "i understand",
                   "mood_1": "1", "mood_2": "2", "mood_3": "3", "mood_4": "4", "mood_5": "5"}.get(command, command)
        prev_inbound_at = participant.last_inbound_at
        participant.last_inbound_at = timezone.now()
        buttons = ()
        classification = None
        analyse = False
        reply_source = "scripted_workflow"
        response_kind = route(text)
        response_language = select_language(text, participant.preferred_language)
        if response_language == "Sheng" and participant.preferred_language != "sheng":
            participant.preferred_language = "sheng"
        elif response_language == "Kiswahili" and participant.preferred_language != "sw":
            participant.preferred_language = "sw"
        elif response_language == "English" and participant.preferred_language != "en":
            val = normalise(text)
            if len(re.findall(r"\b(?:i|my|me|we|you|is|are|am|have|feel|what|how|please)\b", val)) >= 2:
                participant.preferred_language = "en"
        last_inbound = participant.inbound_messages.exclude(pk=incoming.pk).exclude(reply="").order_by("-received_at").first()
        active_safety = (
            participant.alerts.filter(
                status="open",
                priority="high",
                trigger_source__in=("Tier-1 keyword override", "response safety override"),
            ).first()
            if (
                last_inbound
                and last_inbound.reply_source == "scripted_safety"
                and (not prev_inbound_at or prev_inbound_at >= timezone.now() - timedelta(hours=4))
                and command not in ("check in", "check in again", "check-in", "mood", "new chat", "new topic", "start over")
                and extract_mood_score(command, text) is None
                and not re.fullmatch(
                    r"(?:hi+|hey+|hello+|helo+|sasa+|mambo+|niaje+|habari+|sema+|morning|good\s+(?:morning|afternoon|evening))",
                    command,
                )
            )
            else None
        )
        is_booking_step = participant.consented and participant.onboarding_complete and (
            _wants_counsellor_booking(participant, command, text)
            or (participant.flow_state == "booking" and command.isdigit())
        )
        early_signal = None
        if command in ("delete my data", "delete data"):
            participant.deletion_requested_at = participant.deletion_requested_at or timezone.now()
            participant.consented = False
            OutboundMessage.objects.filter(participant=participant, status="pending").update(status="cancelled")
            reply = "Your deletion request is recorded. Check-ins are paused; your profile and linked records will be deleted within 30 days."
        elif participant.deletion_requested_at:
            reply = "Your deletion request is pending. Check-ins are paused."
        elif command in ("privacy", "my data"):
            reply = ("We store your nickname, date of birth (age), WhatsApp ID, check-ins and appointments for assigned care staff. "
                     "Mood and message records are kept for at most 12 months. Type Delete my data to request deletion within 30 days, or Pause to stop check-ins.")
        elif command in ("stop", "pause", "pause check-ins", "not now"):
            participant.consented = False
            participant.consented_at = None
            if participant.flow_state != "age_ineligible":
                participant.flow_state = "menu"
            reply = "No problem at all — I've paused your check-ins for now. My inbox is always open whenever you feel ready to talk again."
            OutboundMessage.objects.filter(participant=participant, status="pending").update(status="cancelled")
            buttons = () if participant.flow_state == "age_ineligible" else (("consent_yes", "I agree"),)
        elif active_safety and bool(re.search(r"\b(?:sina\s+mtu|sina\s+msee|hakuna\s+msee|hakuna\s+mtu|no\s+one|nobody|anyone|alone|pekee?\s+yangu|solo)\b", normalise(text))):
            from .workflows import slot_prompt
            assign_counsellor(participant)
            booking_text = slot_prompt(participant)
            if response_language == "English":
                reply = ("I am concerned about your safety. If you are in immediate danger, please call 999 or 112 in Kenya. "
                         "You are not alone right now; MindBridge is here with you. "
                         "We have caring, confidential counsellors who can speak with you and support you at no cost.\n\n"
                         + booking_text)
            elif response_language == "Kiswahili":
                reply = ("Ninahofia usalama wako. Ikiwa uko hatarini sasa hivi, tafadhali piga 999 au 112 nchini Kenya. "
                         "Huko peke yako; MindBridge tuko hapa kwa ajili yako. "
                         "Tuna washauri wa siri wanaoweza kuzungumza nawe sasa bila gharama yoyote.\n\n"
                         + booking_text)
            else:
                reply = ("Ninahofia safety yako. Kama uko kwa danger sasa hivi, piga 999 ama 112 Kenya. "
                         "Huko solo manze; MindBridge tuko hapa na wewe. "
                         "Tuna counsellors wa siri wako ready kubonga nawe sasa bila malipo yoyote.\n\n"
                         + booking_text)
            reply_source = "scripted_safety"
            buttons = (("request_session", "Book Counsellor"), ("checkin", "Check in"))
        elif response_kind in ("urgent", "friend_risk"):
            # Emergency guidance must not wait for onboarding or model/network calls.
            reply = scripted_reply(response_kind, response_language)
            reply_source = "scripted_safety"
            if participant.consented:
                if participant.flow_state == "note":
                    latest_mood = participant.moods.order_by("-recorded_at").first()
                    if latest_mood and not latest_mood.note:
                        latest_mood.note = text
                        latest_mood.save(update_fields=["note"])
                    participant.flow_state = "menu"
                early_signal = (active_safety.priority, active_safety.reason,
                    active_safety.trigger_source) if active_safety else assess(participant, text) or (
                    "high", "Explicit safety concern", "response safety override")
                priority, reason, source = early_signal
                create_alert(participant, priority, reason, source)
            buttons = ()
        elif not participant.consented:
            if participant.flow_state == "age_ineligible":
                reply = ("Registration is locked for this session because the date of birth provided "
                         "is outside the 13–24 age range supported by MindBridge.")
            elif command in ("i agree", "yes, i agree"):
                participant.consented = True
                participant.consented_at = timezone.now()
                if participant.onboarding_complete:
                    assign_counsellor(participant)
                    participant.flow_state = "mood"
                    reply = WELCOME
                else:
                    participant.flow_state = "nickname"
                    reply = "Karibu sana! What nickname would you like me to call you? You don't need to share your real name — just something you're comfortable with."
            else:
                reply = CONSENT
                buttons = (("consent_yes", "I agree"), ("consent_no", "Not now"))
        elif not participant.onboarding_complete:
            if participant.flow_state == "age_ineligible":
                reply = ("Registration is locked for this session because the date of birth provided "
                         "is outside the 13–24 age range supported by MindBridge.")
            elif participant.flow_state == "nickname":
                if not 2 <= len(text) <= 80:
                    reply = "Please choose a nickname between 2 and 80 characters."
                else:
                    participant.display_name = text
                    participant.flow_state = "age"
                    reply = f"Nice to meet you, {text}! Could you share your date of birth in DD/MM/YYYY format (for example, 14/05/2006) so we can set up the right support for you?"
            elif participant.flow_state == "age":
                dob, calculated_age, dob_status = parse_date_of_birth(text)
                if dob_status == "raw_age":
                    reply = ("Could you share your full date of birth in DD/MM/YYYY format "
                             "(for example, 14/05/2006) rather than just your age?")
                elif dob_status != "ok":
                    reply = ("Please enter a valid date of birth in DD/MM/YYYY format "
                             "(for example, 14/05/2006), or choose Not now.")
                    buttons = (("consent_no", "Not now"),)
                elif not 13 <= calculated_age <= 24:
                    participant.age = None
                    participant.date_of_birth = None
                    participant.flow_state = "age_ineligible"
                    reply = ("Thank you for reaching out to us. This MindBridge prototype is currently set up for youth aged 13–24, "
                             "so we aren't able to complete registration for this account. If you need someone to talk to right away, "
                             "please call 1190 or Kenya emergency services on 999 or 112.")
                else:
                    participant.date_of_birth = dob
                    participant.age = calculated_age
                    if participant.age < 18:
                        participant.flow_state = "minor_consent"
                        reply = ("Before we go ahead, I just want to make sure you're comfortable: your check-ins are kept private for your assigned counsellor, "
                                 "and you can pause or ask us to delete them anytime. MindBridge is here to support you, though it isn't an emergency service. "
                                 "Do you understand and want to continue? This records your agreement, not guardian permission.")
                        buttons = (("minor_yes", "I understand"), ("consent_no", "Not now"))
                    else:
                        participant.onboarding_complete = True
                        assign_counsellor(participant)
                        participant.flow_state = "location"
                        name_greeting = f"Karibu {participant.display_name}! " if participant.display_name else "Karibu! "
                        reply = (f"{name_greeting}Which neighbourhood are you closest to? "
                                 "This helps us link you with counsellors and support closest to your community.")
                        buttons = (("area_kibera", "Kibera"), ("area_mathare", "Mathare"), ("area_kawangware", "Kawangware"), ("area_other", "Other"))
            elif participant.flow_state == "minor_consent":
                if command in ("i understand", "i agree"):
                    participant.minor_assent_at = timezone.now()
                    participant.onboarding_complete = True
                    assign_counsellor(participant)
                    participant.flow_state = "location"
                    name_greeting = f"Karibu {participant.display_name}! " if participant.display_name else "Karibu! "
                    reply = (f"{name_greeting}Which neighbourhood are you closest to? "
                             "This helps us link you with counsellors and support closest to your community.")
                    buttons = (("area_kibera", "Kibera"), ("area_mathare", "Mathare"), ("area_kawangware", "Kawangware"), ("area_other", "Other"))
                else:
                    reply = "Just reply 'I understand' whenever you're ready to continue, or 'Not now' if you'd like to pause."
                    buttons = (("minor_yes", "I understand"), ("consent_no", "Not now"))
            else:
                participant.flow_state = "nickname"
                reply = "Let's finish setting up your profile — what nickname would you like me to call you?"
        elif command in ("who is my counsellor", "who is my counselor", "my counsellor", "my counselor", "counsellor wangu", "mshauri wangu"):
            from .workflows import counsellor_display_name
            assign_counsellor(participant)
            c_name = counsellor_display_name(participant)
            if c_name:
                reply = f"Your assigned MindBridge counsellor is Counsellor {c_name}. Would you like to see their available appointment times or do a quick mood check-in?"
            else:
                reply = "A counsellor is being assigned to your profile. You can still check in or request a session anytime."
            buttons = (("request_session", "Book Counsellor"), ("checkin", "Check in"))
        elif _wants_counsellor_booking(participant, command, text):
            reply = slot_prompt(participant)
            buttons = () if participant.flow_state == "booking" else (("checkin", "Check in"), ("pause", "Pause"))
        elif command in (
            "check in", "check in again", "check-in", "mood", "new chat", "new topic", "start over", "bot", "end session",
        ) or (
            participant.flow_state in ("menu", "booking", "note")
            and bool(re.fullmatch(
                r"(?:hi+|hey+|hello+|helo+|sasa+|mambo+|niaje+|habari+|sema+|morning|good\s+(?:morning|afternoon|evening))",
                command,
            ))
        ):
            participant.flow_state = "mood"
            participant.booking_choices = []
            greeting = f"Karibu tena {participant.display_name}!\n\n" if participant.display_name and command not in ("check in", "check in again", "check-in", "mood") else ""
            reply = f"{greeting}{WELCOME}"
            buttons = (("mood_1", "1 😔"), ("mood_2", "2 😕"), ("mood_3", "3 😐"), ("mood_4", "4 🙂"), ("mood_5", "5 😃"))
        elif participant.flow_state == "booking":
            reply = select_booking(participant, command)
            buttons = (("checkin", "Check in"), ("request_session", "Counsellor"))
        elif participant.flow_state == "location":
            area_map = {
                "area_kibera": "Kibera", "kibera": "Kibera",
                "area_mathare": "Mathare", "mathare": "Mathare",
                "area_kawangware": "Kawangware", "kawangware": "Kawangware",
                "area_mukuru": "Mukuru", "mukuru": "Mukuru",
                "area_korogocho": "Korogocho", "korogocho": "Korogocho",
                "area_other": "Other", "other": "Other",
            }
            mood_score = extract_mood_score(command, text)
            if mood_score is not None:
                MoodEntry.objects.create(participant=participant, score=mood_score, recorded_at=timezone.now())
                participant.flow_state = "note"
                today = timezone.localdate()
                week_start = today - timedelta(days=today.weekday())
                WeeklyCheckIn.objects.update_or_create(
                    participant=participant, week_start=week_start, defaults={"status": "completed"}
                )
                reply = AFTER_MOOD
                analyse = True
                buttons = ()
            else:
                from .workflows import counsellor_display_name
                chosen = area_map.get(command, text.strip()[:80] or "Other")
                participant.area = chosen
                participant.flow_state = "mood"
                participant.save(update_fields=["area"])
                c_name = counsellor_display_name(participant)
                c_intro = (
                    f" You've been paired with Counsellor {c_name}, who is here to support you whenever you'd like to talk or book a session."
                    if c_name else ""
                )
                reply = f"Noted, {participant.area}!{c_intro} Let's do your first check-in.\n\n{WELCOME}"
                buttons = (("mood_1", "1 😔"), ("mood_2", "2 😕"), ("mood_3", "3 😐"), ("mood_4", "4 🙂"), ("mood_5", "5 😃"))
        elif participant.flow_state == "mood" and command in ("area_kibera", "kibera", "area_mathare", "mathare", "area_kawangware", "kawangware", "area_mukuru", "mukuru", "area_korogocho", "korogocho", "area_other", "other"):
            from .workflows import counsellor_display_name
            area_map = {
                "area_kibera": "Kibera", "kibera": "Kibera",
                "area_mathare": "Mathare", "mathare": "Mathare",
                "area_kawangware": "Kawangware", "kawangware": "Kawangware",
                "area_mukuru": "Mukuru", "mukuru": "Mukuru",
                "area_korogocho": "Korogocho", "korogocho": "Korogocho",
            }
            participant.area = area_map[command]
            participant.save(update_fields=["area"])
            c_name = counsellor_display_name(participant)
            c_intro = f" You've been paired with Counsellor {c_name}." if c_name else ""
            reply = f"Noted, {participant.area}!{c_intro} {WELCOME}"
            buttons = (("mood_1", "1 😔"), ("mood_2", "2 😕"), ("mood_3", "3 😐"), ("mood_4", "4 🙂"), ("mood_5", "5 😃"))
        elif participant.flow_state == "counsellor_chat":
            classification = classify_note(text)
            analyse = True
            early_signal = assess(participant, text, classification)
            if early_signal:
                priority, reason, source = early_signal
                create_alert(participant, priority, reason, source)
            if early_signal and early_signal[2] in ("Tier-1 keyword override", "response safety override"):
                reply = scripted_reply("urgent", response_language)
                reply_source = "scripted_safety"
                buttons = (("request_session", "Counsellor"),)
            else:
                # Human counsellor is actively conversing with the participant from the dashboard;
                # log the message and sentiment for the counsellor without interrupting with an AI reply.
                reply = ""
                reply_source = "awaiting_counsellor"
                buttons = ()
        elif extract_mood_score(command, text) is not None and (
            participant.flow_state in ("mood", "note", "location", "menu") or participant.onboarding_complete
        ):
            score_to_save = extract_mood_score(command, text)
            MoodEntry.objects.create(participant=participant, score=score_to_save, recorded_at=timezone.now())
            participant.flow_state = "note"
            today = timezone.localdate()
            week_start = today - timedelta(days=today.weekday())
            WeeklyCheckIn.objects.update_or_create(
                participant=participant, week_start=week_start, defaults={"status": "completed"}
            )
            reply = AFTER_MOOD
            analyse = True
            buttons = ()
        else:
            # Free text remains conversational beyond the first note.
            latest = participant.moods.order_by("-recorded_at").first()
            classification = classify_note(text)
            if participant.flow_state == "note" and latest:
                latest.note = text
                latest.sentiment_label = ""
                latest.sentiment_score = None
                latest.sentiment_source = ""
                latest.sentiment_risk_eligible = False
                if classification:
                    latest.sentiment_label = classification.label
                    latest.sentiment_score = classification.confidence
                    latest.sentiment_source = classification.source
                    latest.sentiment_risk_eligible = classification.risk_eligible
                latest.save(update_fields=["note", "sentiment_label", "sentiment_score",
                                          "sentiment_source", "sentiment_risk_eligible"])
            participant.flow_state = "menu"
            analyse = True
            early_signal = assess(participant, text, classification)
            if early_signal:
                priority, reason, source = early_signal
                create_alert(participant, priority, reason, source)
            session_cutoff = participant.consented_at or participant.created_at
            if latest and latest.recorded_at and latest.recorded_at > session_cutoff:
                session_cutoff = latest.recorded_at
            latest_session = participant.sessions.order_by("-created_at").first()
            if latest_session and latest_session.created_at and latest_session.created_at > session_cutoff:
                session_cutoff = latest_session.created_at
            if prev_inbound_at and prev_inbound_at < timezone.now() - timedelta(hours=4):
                session_cutoff = incoming.received_at
            history = list(participant.inbound_messages.exclude(pk=incoming.pk)
                .exclude(reply="").exclude(reply_source__in=("", "scripted_workflow", "scripted_safety"))
                .filter(received_at__gte=session_cutoff)
                .order_by("-received_at").values("body", "reply")[:6])
            is_early_crisis = bool(
                early_signal and early_signal[2] in ("Tier-1 keyword override", "response safety override")
            )
            if is_early_crisis:
                reply = scripted_reply("urgent", response_language)
                reply_source = "scripted_safety"
            else:
                generated_reply = generate_response(text, {"language": response_language,
                    "history": list(reversed(history))})
                reply = generated_reply or scripted_reply("fallback", response_language)
                reply_source = getattr(generated_reply, "source",
                    "unknown_model_source" if generated_reply else "scripted_fallback")
            # Context-sensitive buttons: keep normal conversation human-like without repetitive menu footers.
            if not is_early_crisis and (len(history) >= 1 and (early_signal or re.search(r"\b(?:counsellor|counselor|mshauri)\b", reply, re.I))):
                buttons = (("request_session", "Counsellor"),)
            else:
                buttons = ()
        participant.save()
        if (participant.consented and participant.onboarding_complete and not analyse
            and command not in ("i agree", "yes, i agree", "i understand", "privacy", "my data", "counsellor",
                "talk to a counsellor", "talk to counsellor", "session", "check in", "check in again", "check-in", "mood")
            and not is_booking_step
            and not command.isdigit()):
            analyse = True  # Include free text sent while choosing an appointment.
        signal = early_signal or (assess(participant, text, classification) if analyse else None)
        if classification:
            incoming.sentiment_label = classification.label
            incoming.sentiment_score = classification.confidence
            incoming.sentiment_source = classification.source
            incoming.sentiment_risk_eligible = classification.risk_eligible
        if signal:
            priority, reason, source = signal
            create_alert(participant, priority, reason, source)
            if source in ("Tier-1 keyword override", "response safety override"):
                if reply_source != "scripted_safety":
                    reply = scripted_reply(response_kind if response_kind in ("urgent", "friend_risk")
                                           else "urgent", response_language)
                reply_source = "scripted_safety"
                buttons = ()
        incoming.reply = reply
        incoming.reply_source = reply_source
        incoming.save(update_fields=["reply", "reply_source", "sentiment_label", "sentiment_score",
                                     "sentiment_source", "sentiment_risk_eligible"])
        incoming.suggested_buttons = buttons
        queue_reply(incoming, buttons)
        return incoming, True
