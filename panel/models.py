from django.db import models
from django.utils import timezone


class InviteCode(models.Model):
    code = models.CharField(max_length=64, unique=True)
    max_uses = models.PositiveIntegerField(default=1)
    used_count = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def is_expired(self):
        return timezone.now() >= self.expires_at

    @property
    def is_exhausted(self):
        return self.used_count >= self.max_uses

    @property
    def status_label(self):
        if self.is_expired:
            return "Expired"
        if self.is_exhausted:
            return "Full"
        return "Active"


class BotUser(models.Model):
    telegram_id = models.BigIntegerField(unique=True)
    username = models.CharField(max_length=128, blank=True, default="")
    full_name = models.CharField(max_length=255, blank=True, default="")
    date_joined = models.DateTimeField(auto_now_add=True)
    invitation_code = models.CharField(max_length=64, blank=True, default="")
    invite_ref = models.ForeignKey(
        InviteCode, null=True, blank=True, on_delete=models.SET_NULL
    )
    is_blocked = models.BooleanField(default=False)
    is_owner = models.BooleanField(default=False)
    awaiting_invite = models.BooleanField(default=False)


class UserSelfSubscription(models.Model):
    user = models.ForeignKey(
        BotUser, related_name="subscriptions", on_delete=models.CASCADE
    )
    self_id = models.CharField(max_length=32)

    class Meta:
        unique_together = ("user", "self_id")


class BotSettings(models.Model):
    proxy_enabled = models.BooleanField(default=False)
    proxy_url = models.CharField(max_length=512, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)


class Poll(models.Model):
    question = models.CharField(max_length=300)
    options = models.JSONField(default=list)
    allows_multiple_answers = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    targeted_count = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)


class PollDelivery(models.Model):
    poll = models.ForeignKey(
        Poll, related_name="deliveries", on_delete=models.CASCADE
    )
    user = models.ForeignKey(BotUser, on_delete=models.CASCADE)
    telegram_poll_id = models.CharField(max_length=128, unique=True, db_index=True)
    chat_id = models.BigIntegerField()
    message_id = models.BigIntegerField()


class PollVote(models.Model):
    poll = models.ForeignKey(Poll, related_name="votes", on_delete=models.CASCADE)
    user = models.ForeignKey(BotUser, on_delete=models.CASCADE)
    option_ids = models.JSONField(default=list)
    voted_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("poll", "user")


class Notice(models.Model):
    title = models.CharField(max_length=200)
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    targeted_count = models.PositiveIntegerField(default=0)
    delivered_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)