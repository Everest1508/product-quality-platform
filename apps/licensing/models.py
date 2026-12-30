from django.conf import settings
from django.db import models


class IssuedLicense(models.Model):
    """One Beforth Retail licence key we signed. The key is tied to one PC (machine ID), so keeping it here is safe."""

    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="licences_issued")
    customer = models.CharField(max_length=120)
    machine = models.CharField(max_length=19, db_index=True, help_text="XXXX-XXXX-XXXX-XXXX, shown on the app's licence screen.")
    issued_on = models.DateField()
    expires_on = models.DateField()
    days = models.PositiveIntegerField()
    note = models.CharField(max_length=255, blank=True, default="")
    key = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.customer} {self.machine} until {self.expires_on}"
