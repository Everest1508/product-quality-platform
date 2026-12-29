from django.apps import AppConfig


class PresenceConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.presence"
    label = "presence"
    verbose_name = "Presence"

    def ready(self):
        from django.db.models.signals import post_delete, post_save

        from apps.presence.service import attendance_changed

        for signal in (post_save, post_delete):
            signal.connect(attendance_changed, sender="attendance.AttendanceRecord", dispatch_uid="presence_attendance")
