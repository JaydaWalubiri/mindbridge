from .models import InboundMessage, RiskAlert


def workspace_counts(request):
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {}
    if user.is_staff:
        open_qs = RiskAlert.objects.filter(status=RiskAlert.OPEN)
        return {
            "nav_open_alerts": open_qs.count(),
            "nav_high_alerts": open_qs.filter(priority="high").count(),
            "nav_awaiting_replies": 0,
        }
    open_qs = RiskAlert.objects.filter(participant__counsellor=user, status=RiskAlert.OPEN)
    awaiting = InboundMessage.objects.filter(
        participant__counsellor=user,
        reply_source="awaiting_counsellor",
        reply="",
    ).count()
    return {
        "nav_open_alerts": open_qs.count(),
        "nav_high_alerts": open_qs.filter(priority="high").count(),
        "nav_awaiting_replies": awaiting,
    }
