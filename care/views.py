import json
import uuid
from functools import wraps
from json import JSONDecodeError
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from datetime import timedelta
import html
import re
from django.http import HttpResponse, HttpResponseNotAllowed, JsonResponse, Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_POST
from .forms import SessionForm, AvailabilityForm
from .models import AvailabilitySlot, CounsellorProfile, InboundMessage, Keyword, OutboundMessage, Participant, RiskAlert, Session, SessionRequest, WeeklyCheckIn, WorkerStatus
from .services import process_message, queue_session_confirmation, valid_turn_signature, send_green_api_message


def assigned(user):
    return Participant.objects.filter(counsellor=user)


def counsellor_only(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if request.user.is_staff:
            return HttpResponseForbidden("Case review and session actions require the assigned counsellor account.")
        return view(request, *args, **kwargs)
    return wrapped


@login_required
def dashboard(request):
    if request.user.is_staff:
        return redirect("admin_dashboard")
    people = assigned(request.user)
    open_alerts = RiskAlert.objects.filter(participant__in=people, status=RiskAlert.OPEN)
    pending = SessionRequest.objects.filter(participant__in=people, status="pending").select_related("participant")
    # Focus sentiment overview on participants with negative or flagged distress
    sentiment_qs = InboundMessage.objects.filter(participant__in=people).exclude(sentiment_label="")
    negative_count = sentiment_qs.filter(sentiment_label__iexact="negative").count()
    positive_count = sentiment_qs.filter(sentiment_label__iexact="positive").count()
    neutral_count = sentiment_qs.filter(sentiment_label__iexact="neutral").count()
    
    # Priority list shows participants expressing negative sentiment first
    recent_sentiment = sentiment_qs.filter(
        sentiment_label__iexact="negative"
    ).select_related("participant").order_by("-received_at")[:5]
    if not recent_sentiment.exists():
        recent_sentiment = sentiment_qs.select_related("participant").order_by("-received_at")[:4]
    context = {
        "pending_requests": pending[:8], "request_count": pending.count(), "active": "dashboard", "total_people": people.count(), "open_count": open_alerts.count(),
        "upcoming_count": Session.objects.filter(participant__in=people, status="scheduled", starts_at__gte=timezone.now()).count(),
        "recent_alerts": open_alerts.select_related("participant")[:6],
        "recent_sentiment": recent_sentiment,
        "sentiment_stats": {"negative": negative_count, "positive": positive_count, "neutral": neutral_count},
        "upcoming_sessions": Session.objects.filter(participant__in=people, status="scheduled",
                                                    starts_at__gte=timezone.now()).select_related("participant")[:4],
    }
    return render(request, "care/dashboard.html", context)


@login_required
def alerts_poll(request):
    """Lightweight JSON feed so the counsellor dashboard can show/sound new high-priority alerts."""
    if request.user.is_staff:
        return JsonResponse({"high_open": 0, "total_open": 0, "latest_high_id": 0})
    open_alerts = RiskAlert.objects.filter(participant__in=assigned(request.user), status=RiskAlert.OPEN)
    high = open_alerts.filter(priority="high").select_related("participant").order_by("-created_at")
    latest = high.first()
    return JsonResponse({
        "high_open": high.count(),
        "total_open": open_alerts.count(),
        "latest_high_id": latest.pk if latest else 0,
        "latest_high_participant": latest.participant.display_name if latest else "",
        "latest_high_reason": latest.reason if latest else "",
    })


@login_required
@counsellor_only
def alerts(request):
    status = request.GET.get("status", "open")
    if status not in ("open", "reviewed", "all"):
        status = "open"
    items = RiskAlert.objects.filter(participant__in=assigned(request.user)).select_related("participant", "reviewed_by")
    if status != "all":
        items = items.filter(status=status)
    return render(request, "care/alerts.html", {"alerts": items, "status": status, "active": "alerts"})


@login_required
@require_POST
@counsellor_only
def review_alert(request, pk):
    alert = get_object_or_404(RiskAlert, pk=pk, participant__in=assigned(request.user))
    if alert.status == RiskAlert.OPEN:
        outcome = request.POST.get("outcome", "follow_up")
        if outcome not in ("concern_confirmed", "false_positive", "follow_up"):
            return JsonResponse({"error": "Invalid review outcome"}, status=400)
        alert.outcome = outcome
        alert.review_note = request.POST.get("review_note", "").strip()[:2000]
        alert.status = RiskAlert.REVIEWED
        alert.reviewed_at = timezone.now()
        alert.reviewed_by = request.user
        alert.save(update_fields=["status", "reviewed_at", "reviewed_by", "outcome", "review_note"])
        messages.success(request, "Alert marked as reviewed.")
    return redirect("alerts")


@login_required
@counsellor_only
def participants(request):
    q = request.GET.get("q", "").strip()
    people = assigned(request.user)
    if q:
        people = people.filter(Q(code__icontains=q) | Q(display_name__icontains=q))
    return render(request, "care/participants.html", {"people": people.order_by("display_name"), "q": q, "active": "participants"})


@login_required
@counsellor_only
def participant_detail(request, pk):
    person = get_object_or_404(assigned(request.user), pk=pk)
    if request.method == "POST" and "area" in request.POST:
        area = request.POST.get("area", "").strip()[:80]
        person.area = area
        person.save(update_fields=["area"])
        messages.success(request, f"Location updated to: {area or 'Not provided'}")
        return redirect("participant_detail", pk=pk)
    all_moods = list(person.moods.order_by("recorded_at"))
    recent_moods = list(person.moods.order_by("-recorded_at")[:8])
    chart_moods = all_moods[-12:]
    return render(request, "care/participant.html", {
        "person": person,
        "chat_entries": person.inbound_messages.all()[:12],
        "active": "participants",
        "latest_checkin": person.weekly_checkins.first(),
        "moods": recent_moods,
        "chart_labels": json.dumps([m.recorded_at.strftime("%d %b") for m in chart_moods]),
        "chart_scores": json.dumps([m.score for m in chart_moods]),
        "alerts": person.alerts.all()[:5],
        "sessions": person.sessions.all()[:5],
    })


@login_required
@counsellor_only
def sessions(request):
    status_filter = request.GET.get("status", "scheduled")
    items = Session.objects.filter(participant__in=assigned(request.user)).select_related("participant", "counsellor")
    if status_filter in ("scheduled", "completed", "cancelled"):
        items = items.filter(status=status_filter)
    elif status_filter == "all":
        pass
    else:
        status_filter = "scheduled"
        items = items.filter(status="scheduled")
    return render(request, "care/sessions.html", {
        "sessions": items, "status_filter": status_filter, "active": "sessions"
    })


@login_required
@counsellor_only
def book_session(request, pk):
    person = get_object_or_404(assigned(request.user), pk=pk)
    form = SessionForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        from .workflows import book_appointment, counsellor_display_name
        user = request.user
        try:
            session, queued = book_appointment(person, user, form.cleaned_data["starts_at"])
        except ValueError as error:
            form.add_error("starts_at", str(error))
        else:
            when = timezone.localtime(session.starts_at).strftime("%a %d %b %Y at %H:%M")
            c_name = counsellor_display_name(person) or (user.get_full_name() or user.username).strip()
            confirm_text = (
                f"Your MindBridge counselling session with Counsellor {c_name} has been scheduled for {when} EAT. "
                "Counsellor " + c_name + " will reach out to you here on WhatsApp when your session starts, or you can reply here if you need to change it."
            )
            sent_live = False
            if person.wa_id and not person.is_simulated and getattr(settings, "GREEN_API_INSTANCE_ID", "") and getattr(settings, "GREEN_API_TOKEN_INSTANCE", ""):
                provider_id = send_green_api_message(person.wa_id, confirm_text)
                if provider_id:
                    sent_live = True
                    if queued:
                        queued.status = "sent"
                        queued.sent_at = timezone.now()
                        queued.provider_message_id = str(provider_id)
                        queued.save(update_fields=["status", "sent_at", "provider_message_id"])
            InboundMessage.objects.create(
                external_id=f"session-confirm:{session.pk}:{uuid.uuid4().hex[:8]}",
                participant=person,
                body="[Session Scheduled by Counsellor]",
                reply=confirm_text,
                reply_source=f"counsellor:{user.username}",
                delivered=bool(sent_live or person.is_simulated),
            )
            messages.success(
                request,
                "Session scheduled and confirmation sent to participant's WhatsApp." if (sent_live or queued)
                else "Session scheduled and logged to participant's conversation timeline."
            )
            return redirect("sessions")
    return render(request, "care/book_session.html", {"person": person, "form": form, "active": "sessions"})


@login_required
@require_POST
@counsellor_only
def send_counsellor_message(request, pk):
    person = get_object_or_404(assigned(request.user), pk=pk)
    c_name = (request.user.get_full_name() or request.user.username).strip()
    action = request.POST.get("action", "send")

    if action == "send_weekly_checkin":
        name_part = f" {person.display_name}" if person.display_name else ""
        checkin_text = (
            f"Sema{name_part}! It's time for your weekly MindBridge check-in. "
            "How have you been feeling this week? Reply with a number from 1 to 5 — 1 ni very low, 5 ni poa kabisa."
        )
        person.flow_state = "mood"
        person.save(update_fields=["flow_state"])
        today = timezone.localdate()
        week_start = today - timedelta(days=today.weekday())
        WeeklyCheckIn.objects.get_or_create(participant=person, week_start=week_start, defaults={"status": "pending"})
        sent_live = False
        if person.wa_id and not person.is_simulated and getattr(settings, "GREEN_API_INSTANCE_ID", "") and getattr(settings, "GREEN_API_TOKEN_INSTANCE", ""):
            provider_id = send_green_api_message(person.wa_id, checkin_text)
            sent_live = bool(provider_id)
        InboundMessage.objects.create(
            external_id=f"weekly-checkin-prompt:{uuid.uuid4().hex[:12]}",
            participant=person,
            body="[Automated Weekly Check-In Prompt Dispatched]",
            reply=checkin_text,
            reply_source="weekly_checkin_scheduler",
            delivered=bool(sent_live or person.is_simulated),
        )
        if sent_live:
            messages.success(request, f"Weekly check-in prompt sent to {person.display_name}'s WhatsApp.")
        else:
            messages.success(request, f"Weekly check-in prompt logged to {person.display_name}'s conversation thread.")
        return redirect("participant_detail", pk=pk)

    if action == "end_chat":
        person.flow_state = "menu"
        person.save(update_fields=["flow_state"])
        closing_text = (
            f"[Counsellor {c_name}]: Thank you for chatting with me today. "
            "I've handed the chat back to the MindBridge assistant so you can continue your check-ins anytime."
        )
        sent_live = False
        if person.wa_id and not person.is_simulated and getattr(settings, "GREEN_API_INSTANCE_ID", "") and getattr(settings, "GREEN_API_TOKEN_INSTANCE", ""):
            provider_id = send_green_api_message(person.wa_id, closing_text)
            sent_live = bool(provider_id)
        InboundMessage.objects.create(
            external_id=f"counsellor-end:{uuid.uuid4().hex[:12]}",
            participant=person,
            body="[Counsellor Ended Live Session Chat]",
            reply=closing_text,
            reply_source=f"counsellor:{request.user.username}",
            delivered=bool(sent_live or person.is_simulated),
        )
        messages.success(request, "Live counsellor chat ended. The automated MindBridge check-in assistant is active again.")
        return redirect("participant_detail", pk=pk)

    raw_msg = request.POST.get("message", "").strip()[:2000]
    if not raw_msg:
        messages.error(request, "Please write a message before sending.")
        return redirect("participant_detail", pk=pk)

    formatted = f"[Counsellor {c_name}]: {raw_msg}"
    person.flow_state = "counsellor_chat"
    person.save(update_fields=["flow_state"])

    sent_live = False
    if person.wa_id and not person.is_simulated and getattr(settings, "GREEN_API_INSTANCE_ID", "") and getattr(settings, "GREEN_API_TOKEN_INSTANCE", ""):
        provider_id = send_green_api_message(person.wa_id, formatted)
        sent_live = bool(provider_id)

    waiting_msg = person.inbound_messages.filter(reply_source="awaiting_counsellor", reply="").order_by("-received_at").first()
    if waiting_msg:
        waiting_msg.reply = formatted
        waiting_msg.reply_source = f"counsellor:{request.user.username}"
        waiting_msg.delivered = bool(sent_live or person.is_simulated)
        waiting_msg.save(update_fields=["reply", "reply_source", "delivered"])
    else:
        InboundMessage.objects.create(
            external_id=f"counsellor-msg:{uuid.uuid4().hex[:12]}",
            participant=person,
            body="[Counsellor Message from Dashboard]",
            reply=formatted,
            reply_source=f"counsellor:{request.user.username}",
            delivered=bool(sent_live or person.is_simulated),
        )

    if sent_live:
        messages.success(request, f"Message delivered to {person.display_name}'s WhatsApp. Live counsellor chat mode is active.")
    else:
        messages.success(request, f"Message recorded in {person.display_name}'s chat thread. Live counsellor chat mode is active.")
    return redirect("participant_detail", pk=pk)


@login_required
@require_POST
@counsellor_only
def send_session_reminder(request, pk):
    session = get_object_or_404(Session, pk=pk, participant__in=assigned(request.user))
    person = session.participant
    c_name = (session.counsellor.get_full_name() or session.counsellor.username).strip()
    when = timezone.localtime(session.starts_at).strftime("%a %d %b %Y at %H:%M")
    reminder_text = (
        f"Reminder: Your MindBridge counselling session with Counsellor {c_name} is scheduled for {when} EAT. "
        f"Counsellor {c_name} will message you right here on WhatsApp when it starts. Reply here if you are ready or need to reschedule."
    )
    sent_live = False
    if person.wa_id and not person.is_simulated and getattr(settings, "GREEN_API_INSTANCE_ID", "") and getattr(settings, "GREEN_API_TOKEN_INSTANCE", ""):
        provider_id = send_green_api_message(person.wa_id, reminder_text)
        sent_live = bool(provider_id)
    InboundMessage.objects.create(
        external_id=f"session-remind:{session.pk}:{uuid.uuid4().hex[:8]}",
        participant=person,
        body="[Session Reminder Sent by Counsellor]",
        reply=reminder_text,
        reply_source=f"counsellor:{request.user.username}",
        delivered=bool(sent_live or person.is_simulated),
    )
    if sent_live:
        messages.success(request, f"WhatsApp reminder sent to {person.display_name}.")
    else:
        messages.success(request, f"Session reminder logged to {person.display_name}'s conversation thread.")
    return redirect("sessions")


@staff_member_required
def admin_dashboard(request):
    from .management.commands.run_workers import TASKS
    workers = []
    for task, interval, _ in TASKS:
        item = WorkerStatus.objects.filter(task=task).first()
        healthy = bool(item and not item.last_error_type and item.last_success_at
                       and item.last_success_at >= timezone.now()-timedelta(seconds=interval+180))
        workers.append({"name": task.capitalize(), "healthy": healthy,
                        "last_success_at": item.last_success_at if item else None})
    return render(request, "care/admin_dashboard.html", {
        "overdue_alerts": RiskAlert.objects.filter(status="open", created_at__lte=timezone.now()-timedelta(hours=24)).select_related("participant"),
        "unassigned": Participant.objects.filter(onboarding_complete=True, counsellor__isnull=True),
        "reviewed_count": RiskAlert.objects.filter(status="reviewed").count(),
        "all_alert_count": RiskAlert.objects.count(),
        "response_rate": round(100 * RiskAlert.objects.filter(status="reviewed").count() / RiskAlert.objects.count()) if RiskAlert.objects.exists() else 0,
        "counsellors": CounsellorProfile.objects.filter(user__is_staff=False).select_related("user").order_by("user__first_name", "user__username"),
        "deletion_requests": Participant.objects.filter(deletion_requested_at__isnull=False),
        "staff_template_ready": bool(settings.TURN_STAFF_TEMPLATE_NAME and settings.TURN_TEMPLATE_NAMESPACE),
        "support_template_ready": bool(settings.TURN_SUPPORT_TEMPLATE_NAME and settings.TURN_TEMPLATE_NAMESPACE),
        "debug_preview": settings.DEBUG, "active": "admin", "participants_count": Participant.objects.count(),
        "counsellor_count": CounsellorProfile.objects.filter(user__is_active=True, user__is_staff=False).count(),
        "pending_count": SessionRequest.objects.filter(status="pending").count(),
        "open_count": RiskAlert.objects.filter(status="open").count(),
        "keywords": Keyword.objects.filter(is_active=True).count(),
        "outbound_pending": OutboundMessage.objects.filter(status="pending").count(),
        "outbound_failed": OutboundMessage.objects.filter(status="failed").count(),
        "workers": workers,
        "sentiment_enabled": settings.SENTIMENT_ENABLED,
        "sentiment_risk_enabled": settings.SENTIMENT_RISK_ENABLED,
        "conversation_configured": bool(settings.CONVERSATION_ENABLED and settings.CONVERSATION_URL and settings.CONVERSATION_API_TOKEN),
        "turn_ready": bool(settings.TURN_WEBHOOK_SECRET and settings.TURN_API_TOKEN),
        "template_ready": bool(settings.TURN_TEMPLATE_NAMESPACE and settings.TURN_CHECKIN_TEMPLATE_NAME),
        "green_api_ready": bool(getattr(settings, "GREEN_API_INSTANCE_ID", "") and getattr(settings, "GREEN_API_TOKEN_INSTANCE", "")),
        "green_api_instance": getattr(settings, "GREEN_API_INSTANCE_ID", ""),
        "recent_participants": Participant.objects.select_related("counsellor").order_by("is_simulated", "-last_inbound_at", "-created_at")[:10],
    })


@ensure_csrf_cookie
def whatsapp_preview(request):
    if not settings.DEBUG:
        raise Http404("Local simulator is disabled outside development.")
    return render(request, "care/whatsapp_preview.html")


@csrf_exempt
def turn_webhook(request):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if len(request.body) > 1024 * 1024:
        return JsonResponse({"error": "payload too large"}, status=413)
    if not valid_turn_signature(request.body, request.headers.get("X-Turn-Hook-Signature", "")):
        return JsonResponse({"error": "invalid signature"}, status=403)
    if request.headers.get("X-Turn-Hook-Subscription") != "whatsapp":
        return JsonResponse({"received": 0})
    try:
        payload = json.loads(request.body)
    except (JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"error": "invalid json"}, status=400)
    if not isinstance(payload, dict) or not isinstance(payload.get("messages", []), list):
        return JsonResponse({"error": "invalid messages"}, status=400)
    processed = 0
    for message in payload.get("messages", [])[:25]:
        if not isinstance(message, dict):
            continue
        if message.get("type") not in ("text", "interactive") or not message.get("id") or not message.get("from"):
            continue
        if message["type"] == "interactive":
            interactive = message.get("interactive")
            if not isinstance(interactive, dict):
                continue
            choice = interactive.get("button_reply") or interactive.get("list_reply") or {}
            if not isinstance(choice, dict):
                continue
            body = choice.get("id") or choice.get("title", "")
        else:
            text_payload = message.get("text")
            if not isinstance(text_payload, dict):
                continue
            body = text_payload.get("body", "")
        if not isinstance(body, str) or not body.strip():
            continue
        wa_id = str(message["from"])[:32]
        person, _ = Participant.objects.get_or_create(wa_id=wa_id, defaults={
            "code": "MB-" + uuid.uuid4().hex[:12].upper(),
            "display_name": "Participant " + uuid.uuid4().hex[:6].upper(),
        })
        process_message(person, body, str(message["id"])[:128])
        processed += 1
    return JsonResponse({"received": processed})


@csrf_exempt
def green_api_webhook(request):
    """GREEN-API WhatsApp webhook endpoint for live WhatsApp messaging."""
    if request.method in ("GET", "HEAD"):
        return JsonResponse({"status": "active", "service": "Green API Webhook"})
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST", "GET", "HEAD"])

    try:
        raw_body = request.body.decode("utf-8") if isinstance(request.body, bytes) else request.body
        payload = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"error": "invalid json"}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({"error": "invalid payload"}, status=400)

    type_webhook = payload.get("typeWebhook")
    # Acknowledge non-incoming message events (status updates, device state, outgoing notifications)
    if type_webhook != "incomingMessageReceived":
        return JsonResponse({"status": "ignored", "type": type_webhook})

    sender_data = payload.get("senderData") or {}
    chat_id = sender_data.get("chatId") or sender_data.get("sender") or ""
    if not chat_id:
        return JsonResponse({"status": "missing_chat_id"}, status=400)

    # Ignore WhatsApp group messages
    if "@g.us" in chat_id:
        return JsonResponse({"status": "ignored_group"})

    wa_id = re.sub(r"@(c\.us|s\.whatsapp\.net|lid)$", "", chat_id).strip()[:32]
    profile_name = sender_data.get("senderName") or sender_data.get("chatName") or sender_data.get("senderContactName") or ""
    message_id = payload.get("idMessage") or f"ga-{uuid.uuid4().hex[:12]}"

    message_data = payload.get("messageData") or {}
    type_msg = message_data.get("typeMessage")
    body = ""
    if type_msg == "textMessage":
        body = (message_data.get("textMessageData") or {}).get("textMessage", "")
    elif type_msg in ("extendedTextMessage", "quotedMessage"):
        ext_data = message_data.get("extendedTextMessageData") or message_data.get("extendedTextMessage") or {}
        if isinstance(ext_data, dict):
            body = ext_data.get("text", "")
        elif isinstance(ext_data, str):
            body = ext_data
        if not body:
            body = message_data.get("textMessage", "")
    elif type_msg == "buttonsResponseMessage":
        btn = message_data.get("buttonsResponseMessage") or {}
        body = btn.get("selectedButtonId") or btn.get("selectedDisplayText") or ""
    elif type_msg == "listResponseMessage":
        lst = message_data.get("listResponseMessage") or {}
        body = lst.get("selectedRowId") or lst.get("title") or ""
    else:
        # Check any nested text payload
        ext_data = message_data.get("extendedTextMessageData") or message_data.get("extendedTextMessage") or {}
        if isinstance(ext_data, dict):
            body = ext_data.get("text", "")
        if not body:
            body = (message_data.get("textMessageData") or {}).get("textMessage", "")
        if not body:
            body = message_data.get("textMessage") or ""

    body = str(body).strip()
    if not wa_id or not body:
        return JsonResponse({"status": "empty_message"})

    person, _ = Participant.objects.get_or_create(wa_id=wa_id, defaults={
        "code": "MB-" + uuid.uuid4().hex[:12].upper(),
        "display_name": profile_name or ("Participant " + uuid.uuid4().hex[:6].upper()),
    })

    incoming, created = process_message(person, body, message_id[:128])
    reply_text = incoming.reply or ""

    buttons = getattr(incoming, "suggested_buttons", None) or ()
    if buttons:
        btn_block = "\n".join([f"- {title}" for _, title in buttons])
        if btn_block not in reply_text:
            reply_text = f"{reply_text}\n\n{btn_block}"

    sent_provider_id = None
    if created and reply_text:
        # Claim the OutboundMessage (and any duplicate session confirmation queued during in-chat booking)
        # before network I/O so deliver_due() never sends a duplicate or out-of-order reply later
        OutboundMessage.objects.filter(
            participant=person,
            status="pending",
        ).filter(
            Q(dedupe_key=f"reply:{incoming.external_id}") | Q(dedupe_key__startswith="session:")
        ).update(
            status="sent",
            sent_at=timezone.now(),
        )
        sent_provider_id = send_green_api_message(chat_id, reply_text)
        if sent_provider_id:
            OutboundMessage.objects.filter(
                participant=person,
            ).filter(
                Q(dedupe_key=f"reply:{incoming.external_id}") | Q(dedupe_key__startswith="session:", provider_message_id="")
            ).update(
                status="sent",
                sent_at=timezone.now(),
                provider_message_id=sent_provider_id
            )
            InboundMessage.objects.filter(pk=incoming.pk).update(delivered=True)
        else:
            OutboundMessage.objects.filter(
                dedupe_key=f"reply:{incoming.external_id}",
                provider_message_id=""
            ).update(status="pending")

    return JsonResponse({
        "status": "ok",
        "message_id": message_id,
        "reply_sent": bool(sent_provider_id)
    })


@login_required
def availability(request):
    from .workflows import overlapping
    form = AvailabilityForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            slot_user = form.cleaned_data.get("counsellor") or request.user
            get_user_model().objects.select_for_update().get(pk=slot_user.pk)
            when = form.cleaned_data["starts_at"]
            slots = AvailabilitySlot.objects.filter(counsellor=slot_user, is_active=True,
                starts_at__gt=when-timedelta(minutes=30), starts_at__lt=when+timedelta(minutes=30))
            if overlapping(slot_user, when) or slots.exists():
                form.add_error("starts_at", "This time overlaps an appointment or an existing available slot.")
            else:
                AvailabilitySlot.objects.update_or_create(counsellor=slot_user, starts_at=when,
                                                         defaults={"is_active": True})
                messages.success(request, "Available appointment time added.")
                return redirect("availability")
    return render(request, "care/availability.html", {"active": "availability", "form": form,
        "slots": AvailabilitySlot.objects.filter(starts_at__gt=timezone.now()).filter(Q(is_active=True) | Q(session__isnull=False)).filter(Q(counsellor=request.user) if not request.user.is_staff else Q(counsellor__is_staff=False)).select_related("counsellor")})


@login_required
@require_POST
def remove_availability(request, pk):
    slots = AvailabilitySlot.objects.all() if request.user.is_staff else AvailabilitySlot.objects.filter(counsellor=request.user)
    slot = get_object_or_404(slots, pk=pk)
    with transaction.atomic():
        # Use the same counsellor lock as booking, then recheck the slot.
        get_user_model().objects.select_for_update().get(pk=slot.counsellor_id)
        slot = get_object_or_404(slots.select_for_update(), pk=pk)
        if slot.session_id:
            messages.error(request, "Cancel the booked appointment before removing this time.")
        else:
            slot.delete()
            messages.success(request, "Available appointment time deleted.")
    return redirect("availability")


@login_required
@require_POST
@counsellor_only
def update_session(request, pk):
    session = get_object_or_404(Session, pk=pk, participant__in=assigned(request.user))
    status = request.POST.get("status")
    if status not in ("completed", "cancelled"):
        return JsonResponse({"error": "Invalid session status"}, status=400)
    if session.status == "scheduled":
        with transaction.atomic():
            get_user_model().objects.select_for_update().get(pk=session.counsellor_id)
            session = Session.objects.select_for_update().get(pk=pk)
            if session.status == "scheduled":
                session.status = status
                session.save(update_fields=["status"])
                if session.participant.flow_state == "counsellor_chat":
                    session.participant.flow_state = "menu"
                    session.participant.save(update_fields=["flow_state"])
                AvailabilitySlot.objects.filter(session=session).update(session=None, is_active=False)
                # An existing confirmation must not be delivered after a cancellation.
                OutboundMessage.objects.filter(dedupe_key__in=[f"session:{pk}", f"staff-session:{pk}"],
                                               status="pending").update(status="cancelled")
                messages.success(request, f"Session {status}. Contact the participant to confirm any change.")
    return redirect("sessions")


@staff_member_required
@require_POST
def assign_waiting(request):
    from .workflows import assign_counsellor
    count = 0
    with transaction.atomic():
        for person in Participant.objects.select_for_update().filter(onboarding_complete=True,
                consented=True, counsellor__isnull=True, deletion_requested_at__isnull=True):
            count += bool(assign_counsellor(person))
    messages.success(request, f"Assigned {count} waiting participants to eligible counsellors.")
    return redirect("admin_dashboard")


@require_POST
def simulator_message(request):
    if not settings.DEBUG:
        raise Http404("Local simulator is disabled outside development.")
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid request"}, status=400)
    if not isinstance(data, dict) or not isinstance(data.get("body", ""), str):
        return JsonResponse({"error": "Invalid message"}, status=400)
    body = data.get("body", "").strip()[:1000]
    if not body:
        return JsonResponse({"error": "Write a message first"}, status=400)
    key = "simulated_participant_id"
    if data.get("clear_all"):
        Participant.objects.filter(is_simulated=True, code__startswith="MB-CHAT-").delete()
        person = None
    else:
        person = Participant.objects.filter(pk=request.session.get(key), is_simulated=True).first()
    if not person or data.get("reset"):
        if person and person.flow_state == "age_ineligible" and not data.get("clear_all"):
            pass
        else:
            person = Participant.objects.create(code="MB-CHAT-"+uuid.uuid4().hex[:10].upper(),
                        display_name="New participant", is_simulated=True)
            request.session[key] = person.pk
    if getattr(request.user, "is_authenticated", False) and not getattr(request.user, "is_staff", False):
        if not person.counsellor_id:
            person.counsellor = request.user
            person.save(update_fields=["counsellor"])
    incoming, _ = process_message(person, body, "test-chat:"+uuid.uuid4().hex)
    person.refresh_from_db()
    is_staff = getattr(request.user, "is_staff", False)
    profile_url = f"/admin/care/participant/{person.pk}/change/" if is_staff else f"/participants/{person.pk}/"
    return JsonResponse({
        "reply": incoming.reply,
        "buttons": getattr(incoming, "suggested_buttons", ()),
        "code": person.code,
        "profile_url": profile_url,
        "state": person.flow_state,
        "assigned_to": (
            person.counsellor.get_full_name() or person.counsellor.username
            if person.counsellor_id else "Awaiting assignment"
        ),
        "sentiment": {
            "enabled": settings.SENTIMENT_ENABLED,
            "label": incoming.sentiment_label or None,
            "confidence": incoming.sentiment_score,
            "source": incoming.sentiment_source or None,
            "risk_enabled": settings.SENTIMENT_RISK_ENABLED,
        },
    })
