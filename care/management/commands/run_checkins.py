from django.core.management.base import BaseCommand
from care.services import deliver_due, run_weekly_checkins


class Command(BaseCommand):
    help = "Update weekly check-ins, missed alerts and queue/deliver weekly check-in prompts. Run daily."

    def add_arguments(self, parser):
        parser.add_argument(
            "--send-now",
            action="store_true",
            help="Force-queue and deliver weekly check-in prompts immediately (useful for live demos on non-Mondays).",
        )

    def handle(self, *args, **options):
        force = bool(options.get("send_now"))
        created, missed = run_weekly_checkins(force_prompt=force)
        delivered = deliver_due() if force else 0
        msg = f"Created {created} cycles; closed {missed} missed cycles"
        if force:
            msg += f"; delivered {delivered} weekly check-in prompt(s)"
        self.stdout.write(msg)
