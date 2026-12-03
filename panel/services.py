import logging
from django.db import transaction
from django.db.models import F
from django.utils import timezone
import config
import telegram_api
from panel.models import (
    BotUser,
    InviteCode,
    Notice,
    Poll,
    PollDelivery,
    PollVote,
    UserSelfSubscription,
)

logger = logging.getLogger("foodPlanChecker.panel")

# Telegram rejects messages longer than 4096 characters; keep a margin.
MAX_MESSAGE_CHARS = 4000


def _split_message(text, limit=MAX_MESSAGE_CHARS):
    """Split ``text`` into chunks of at most ``limit`` characters."""
    text = str(text or "")
    if len(text) <= limit:
        return [text]
    chunks = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = line
        else:
            current += line
    if current:
        chunks.append(current)
    return chunks

def get_subscribed_chat_ids(self_id):
    return list(
        BotUser.objects.filter(
            is_blocked=False,
            awaiting_invite=False,
            subscriptions__self_id=str(self_id),
        ).values_list("telegram_id", flat=True)
    )


def is_user_blocked(telegram_id):
    return BotUser.objects.filter(
        telegram_id=telegram_id, is_blocked=True
    ).exists()


def mark_user_unreachable(chat_id, exc):
    """
    Mark a user as blocked when Telegram reports 403 (bot blocked by user).

    Called by ``notify`` for watcher fan-out and directly by the panel
    broadcasts. The owner account is never auto-blocked.
    """
    status = getattr(exc, "status", None)
    if status != 403:
        return
    updated = BotUser.objects.filter(
        telegram_id=chat_id, is_owner=False, is_blocked=False
    ).update(is_blocked=True)
    if updated:
        logger.info("User %s blocked the bot; marked as blocked", chat_id)


def _sender_fields(sender):
    username = sender.get("username") or ""
    full_name = " ".join(
        part for part in (sender.get("first_name"), sender.get("last_name")) if part
    ).strip()
    return username, full_name


def ensure_owner_user(sender):
    username, full_name = _sender_fields(sender)
    BotUser.objects.update_or_create(
        telegram_id=sender["id"],
        defaults={
            "username": username,
            "full_name": full_name,
            "is_owner": True,
            "is_blocked": False,
            "awaiting_invite": False,
            "invitation_code": "OWNER",
        },
    )


def authorize_or_redeem(sender, text):
    """Returns (status, reply_text) where status is ok|already_started|new_start|uninvited_prompt|redeemed|prompt|error|blocked."""
    user_id = sender["id"]
    username, full_name = _sender_fields(sender)
    user = BotUser.objects.filter(telegram_id=user_id).first()

    text = (text or "").strip()
    parts = text.split(maxsplit=1)
    cmd = parts[0].split("@", 1)[0].lower() if parts else ""

    if user is not None:
        if user.is_blocked:
            return "blocked", ""
        if not user.awaiting_invite:
            if user.username != username or user.full_name != full_name:
                user.username = username
                user.full_name = full_name
                user.save(update_fields=["username", "full_name"])
            if cmd == "/start":
                return "already_started", "تو قبلاً بات رو استارت زدی! ولی اگه سؤالی هست بزن رو این لینک شاید برطرف شه: help/"
            return "ok", ""

    # New user or user awaiting invite
    if cmd == "/start" and len(parts) == 1:
        BotUser.objects.update_or_create(
            telegram_id=user_id,
            defaults={
                "username": username,
                "full_name": full_name,
                "awaiting_invite": True,
            },
        )
        return "new_start", (
            "خوش اومدی 🔥\n"
            "هدف این بات اینه که غذا های خوب رو رزرو کنیم و متأسفانه باید کد دعوت داشته باشی :(\n"
            "🍀 اگه کد دعوت داری بزن رو این و اونو وارد کن: invite_code/\n"
            "❔بعدش برای راهنمایی استفاده از بات، از این دستور استفاده کن: help/"
        )

    # Uninvited user sending any other command or code
    if cmd.startswith("/") and cmd != "/start":
        BotUser.objects.update_or_create(
            telegram_id=user_id,
            defaults={
                "username": username,
                "full_name": full_name,
                "awaiting_invite": True,
            },
        )
        return "uninvited_prompt", (
            "تو هنوز کد دعوتت رو نزدی و متأسفانه بدون دعوت شدن، نمیتونی از بات استفاده کنی ☹️\n"
            "برای وارد کردن کد دعوت، رو این کلیک کن: invite_code/"
        )

    candidate_code = parts[1].strip() if cmd == "/start" else text.strip()
    if not candidate_code:
        BotUser.objects.update_or_create(
            telegram_id=user_id,
            defaults={
                "username": username,
                "full_name": full_name,
                "awaiting_invite": True,
            },
        )
        return "uninvited_prompt", (
            "تو هنوز کد دعوتت رو نزدی و متأسفانه بدون دعوت شدن، نمیتونی از بات استفاده کنی ☹️\n"
            "برای وارد کردن کد دعوت، رو این کلیک کن: invite_code/"
        )

    now = timezone.now()

    with transaction.atomic():
        invite = InviteCode.objects.filter(code__iexact=candidate_code).first()
        if invite is None or invite.expires_at <= now:
            BotUser.objects.update_or_create(
                telegram_id=user_id,
                defaults={
                    "username": username,
                    "full_name": full_name,
                    "awaiting_invite": True,
                },
            )
            return "error", (
                "متاسفام ولی این کد دعوت صحیح نیست ☹️\n"
                "دوباره تلاش کن: invite_code/"
            )

        updated = InviteCode.objects.filter(
            pk=invite.pk, used_count__lt=F("max_uses"), expires_at__gt=now
        ).update(used_count=F("used_count") + 1)
        if not updated:
            BotUser.objects.update_or_create(
                telegram_id=user_id,
                defaults={
                    "username": username,
                    "full_name": full_name,
                    "awaiting_invite": True,
                },
            )
            return "error", (
                "متاسفام ولی این کد دعوت صحیح نیست ☹️\n"
                "دوباره تلاش کن: invite_code/"
            )

        BotUser.objects.update_or_create(
            telegram_id=user_id,
            defaults={
                "username": username,
                "full_name": full_name,
                "invitation_code": invite.code,
                "invite_ref": invite,
                "awaiting_invite": False,
                "is_blocked": False,
            },
        )

    return "redeemed", "مبارکه! خوش اومدی به جمع مون 🥳"


def build_selfs_keyboard(telegram_id, selfs):
    user = BotUser.objects.filter(telegram_id=telegram_id).first()
    selected = set()
    if user:
        selected = set(
            user.subscriptions.values_list("self_id", flat=True)
        )

    rows = []
    current_row = []
    for item in selfs:
        mark = "✅" if item["id"] in selected else "⬜️"
        current_row.append({
            "text": f"{mark} {item['name']}",
            "callback_data": f"self_toggle:{item['id']}",
        })
        if len(current_row) == 2:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)

    rows.append([
        {"text": "✅ انتخاب همه", "callback_data": "self_all"},
        {"text": "🗑 پاک کردن همه", "callback_data": "self_clear"},
    ])
    rows.append([{"text": "✔️ ذخیره و بستن", "callback_data": "self_done"}])
    return {"inline_keyboard": rows}


def handle_selfs_callback(cb_id, user_id, chat_id, message_id, data, selfs):
    user = BotUser.objects.filter(telegram_id=user_id).first()
    if user is None or user.is_blocked or user.awaiting_invite:
        telegram_api.answer_callback_query(cb_id)
        return

    if data.startswith("self_toggle:"):
        self_id = data.split(":", 1)[1]
        valid_ids = {str(item["id"]) for item in selfs}
        if self_id not in valid_ids:
            telegram_api.answer_callback_query(cb_id, text="این سلف معتبر نیست.")
            return
        sub, created = UserSelfSubscription.objects.get_or_create(
            user=user, self_id=self_id
        )
        if not created:
            sub.delete()
        telegram_api.answer_callback_query(cb_id)
    elif data == "self_all":
        existing = set(user.subscriptions.values_list("self_id", flat=True))
        UserSelfSubscription.objects.bulk_create([
            UserSelfSubscription(user=user, self_id=item["id"])
            for item in selfs if item["id"] not in existing
        ])
        telegram_api.answer_callback_query(cb_id, text="همه سلف‌ها انتخاب شدند")
    elif data == "self_clear":
        user.subscriptions.all().delete()
        telegram_api.answer_callback_query(cb_id, text="انتخاب‌ها پاک شدند")
    elif data == "self_done":
        count = user.subscriptions.count()
        telegram_api.answer_callback_query(
            cb_id, text=f"ذخیره شد ({count} سلف انتخاب‌شده) ✅"
        )
        try:
            telegram_api.edit_message_text(
                chat_id,
                message_id,
                "سلف های مد نظرت با موفقیت ذخیره شد! 🥳",
                reply_markup=None,
            )
        except Exception:
            try:
                telegram_api.edit_message_reply_markup(chat_id, message_id, None)
            except Exception:
                pass
        return

    markup = build_selfs_keyboard(user_id, selfs)
    try:
        telegram_api.edit_message_reply_markup(chat_id, message_id, markup)
    except Exception as exc:
        logger.debug("Could not refresh keyboard: %s", exc)


def record_poll_answer(poll_answer):
    tg_poll_id = poll_answer.get("poll_id")
    voter = poll_answer.get("user") or {}
    voter_id = voter.get("id")
    option_ids = poll_answer.get("option_ids") or []
    if not tg_poll_id or voter_id is None:
        return

    delivery = (
        PollDelivery.objects.select_related("poll", "user")
        .filter(telegram_poll_id=tg_poll_id)
        .first()
    )
    if delivery is None or delivery.user.telegram_id != voter_id:
        return

    if not option_ids:
        PollVote.objects.filter(poll=delivery.poll, user=delivery.user).delete()
    else:
        PollVote.objects.update_or_create(
            poll=delivery.poll,
            user=delivery.user,
            defaults={"option_ids": option_ids},
        )


def dispatch_poll(poll_id):
    poll = Poll.objects.get(pk=poll_id)
    users = list(BotUser.objects.filter(is_blocked=False, awaiting_invite=False))
    Poll.objects.filter(pk=poll_id).update(targeted_count=len(users))
    sent = 0
    for user in users:
        try:
            msg = telegram_api.send_poll(
                user.telegram_id,
                poll.question,
                poll.options,
                is_anonymous=False,
                allows_multiple_answers=poll.allows_multiple_answers,
            )
            tg_poll_id = (msg.get("poll") or {}).get("id")
            if tg_poll_id:
                PollDelivery.objects.create(
                    poll=poll,
                    user=user,
                    telegram_poll_id=tg_poll_id,
                    chat_id=user.telegram_id,
                    message_id=msg["message_id"],
                )
                sent += 1
        except Exception as exc:
            logger.error("Failed sending poll to %s: %s", user.telegram_id, exc)
            mark_user_unreachable(user.telegram_id, exc)
    Poll.objects.filter(pk=poll_id).update(sent_count=sent)


def dispatch_notice(notice_id):
    notice = Notice.objects.get(pk=notice_id)
    users = list(BotUser.objects.filter(is_blocked=False, awaiting_invite=False))
    Notice.objects.filter(pk=notice_id).update(targeted_count=len(users))
    delivered = 0
    failed = 0
    text = f"📢 {notice.title}\n\n{notice.body}"
    for user in users:
        try:
            for chunk in _split_message(text):
                telegram_api.send_message(user.telegram_id, chunk)
            delivered += 1
        except Exception as exc:
            failed += 1
            logger.error("Failed sending notice to %s: %s", user.telegram_id, exc)
            mark_user_unreachable(user.telegram_id, exc)
    Notice.objects.filter(pk=notice_id).update(
        delivered_count=delivered, failed_count=failed
    )