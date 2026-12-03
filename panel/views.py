"""Admin panel views (HTTP Basic Auth) plus the Telegram webhook and healthz."""

import hmac
import json
import secrets
import threading
from datetime import datetime, timedelta

from django.contrib import messages
from django.db import IntegrityError
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

import bot
import config
import state
import telegram_api
import timeutil
from panel.auth import basic_auth_required
from panel.models import BotSettings, BotUser, InviteCode, Notice, Poll, PollVote
from panel.services import dispatch_notice, dispatch_poll


def _jalali(dt):
    """Format a datetime in the Jalali calendar (Tehran time)."""
    if dt is None:
        return "—"
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timeutil.TEHRAN_TZ)
    return timeutil.format_jalali_datetime(dt.astimezone(timeutil.TEHRAN_TZ))


def _parse_local_datetime(raw):
    """Parse a ``datetime-local`` form value as Tehran time, or return None."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if timezone.is_naive(parsed):
        parsed = parsed.replace(tzinfo=timeutil.TEHRAN_TZ)
    return parsed


def _generate_invite_code(length=8):
    """Return a short, unused, human-friendly invite code."""
    for _ in range(10):
        candidate = (
            secrets.token_urlsafe(12)
            .replace("-", "")
            .replace("_", "")
            .upper()[:length]
        )
        if candidate and not InviteCode.objects.filter(code=candidate).exists():
            return candidate
    # Extremely unlikely; fall back to a longer token.
    return secrets.token_hex(8).upper()


def _dispatch_async(fn, pk):
    """Run a broadcast in the bot worker pool, or a thread if it is saturated."""
    if not bot.WORKERS.submit(fn, pk):
        threading.Thread(
            target=fn,
            args=(pk,),
            daemon=True,
            name="panel-dispatch",
        ).start()


# -- public endpoints -------------------------------------------------------


def healthz_view(request):
    status, payload = bot._health_status()
    return JsonResponse(payload, status=status)


@csrf_exempt
@require_POST
def telegram_webhook_view(request):
    if bot._SHUTDOWN.is_set():
        return JsonResponse({"ok": False}, status=503)

    expected = config.webhook_secret()
    if expected:
        received = request.META.get("HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN", "")
        if not hmac.compare_digest(received.encode(), expected.encode()):
            return JsonResponse({"ok": False}, status=403)

    if len(request.body) > bot.MAX_BODY_BYTES:
        return JsonResponse({"ok": False}, status=413)
    try:
        update = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False}, status=400)
    if not isinstance(update, dict):
        return JsonResponse({"ok": False}, status=400)

    update_id = update.get("update_id")
    if bot.SEEN_UPDATES.is_seen(update_id):
        return JsonResponse({"ok": True})
    if not bot.WORKERS.submit(bot._safe_process, update):
        return JsonResponse({"ok": False}, status=503)
    bot.SEEN_UPDATES.mark_seen(update_id)
    return JsonResponse({"ok": True})


# -- users ------------------------------------------------------------------


@basic_auth_required
def users_view(request):
    q = request.GET.get("q", "").strip()
    status_filter = request.GET.get("status", "").strip().lower()

    self_names = {s["id"]: s["name"] for s in (state.load_selfs() or [])}
    qs = (
        BotUser.objects.filter(awaiting_invite=False)
        .prefetch_related("subscriptions")
        .order_by("-date_joined")
    )
    if q:
        lookup = (
            Q(username__icontains=q)
            | Q(full_name__icontains=q)
            | Q(invitation_code__icontains=q)
        )
        if q.isdigit():
            lookup |= Q(telegram_id=int(q))
        qs = qs.filter(lookup)
    if status_filter == "active":
        qs = qs.filter(is_blocked=False)
    elif status_filter == "blocked":
        qs = qs.filter(is_blocked=True)

    users = []
    for u in qs:
        users.append({
            "obj": u,
            "joined_jalali": _jalali(u.date_joined),
            "halls": [
                self_names.get(s.self_id, s.self_id)
                for s in u.subscriptions.all()
            ],
        })

    totals = {
        "all": BotUser.objects.filter(awaiting_invite=False).count(),
        "active": BotUser.objects.filter(
            awaiting_invite=False, is_blocked=False
        ).count(),
        "blocked": BotUser.objects.filter(
            awaiting_invite=False, is_blocked=True
        ).count(),
    }
    return render(request, "panel/users.html", {
        "users": users,
        "q": q,
        "status_filter": status_filter,
        "totals": totals,
        "section": "users",
    })


@basic_auth_required
@require_POST
def toggle_block_view(request, pk):
    user = get_object_or_404(BotUser, pk=pk)
    if user.is_owner:
        messages.error(request, "The owner account cannot be blocked.")
    else:
        user.is_blocked = not user.is_blocked
        user.save(update_fields=["is_blocked"])
        messages.success(
            request,
            f"User {user.telegram_id} "
            + ("blocked." if user.is_blocked else "unblocked."),
        )
    return redirect("users")


# -- invite codes -----------------------------------------------------------


@basic_auth_required
def invites_view(request):
    if request.method == "POST":
        code = request.POST.get("code", "").strip().upper()
        if not code:
            code = _generate_invite_code()

        try:
            max_uses = int(request.POST.get("max_uses") or 1)
        except (TypeError, ValueError):
            max_uses = 0
        if max_uses < 1:
            messages.error(request, "Max uses must be a positive whole number.")
            return redirect("invites")

        expires_at = _parse_local_datetime(request.POST.get("expires_at"))
        if expires_at is None:
            messages.error(request, "A valid expiration date/time is required.")
            return redirect("invites")
        if expires_at <= timezone.now():
            messages.error(request, "The expiration date must be in the future.")
            return redirect("invites")

        try:
            InviteCode.objects.create(
                code=code, max_uses=max_uses, expires_at=expires_at
            )
        except IntegrityError:
            messages.error(request, f"Invite code {code!r} already exists.")
        else:
            messages.success(request, f"Invite code {code} created.")
        return redirect("invites")

    invites = [
        {"obj": inv, "expires_jalali": _jalali(inv.expires_at)}
        for inv in InviteCode.objects.order_by("-created_at")
    ]
    default_expiry = (
        timezone.now() + timedelta(days=7)
    ).astimezone(timeutil.TEHRAN_TZ).strftime("%Y-%m-%dT%H:%M")
    return render(request, "panel/invites.html", {
        "invites": invites,
        "default_expiry": default_expiry,
        "section": "invites",
    })


@basic_auth_required
@require_POST
def delete_invite_view(request, pk):
    invite = get_object_or_404(InviteCode, pk=pk)
    code = invite.code
    invite.delete()
    messages.success(
        request,
        f"Invite code {code} deleted. Users who joined with it are kept.",
    )
    return redirect("invites")


# -- proxy & bot ------------------------------------------------------------


@basic_auth_required
def proxy_view(request):
    settings_obj = BotSettings.objects.first() or BotSettings.objects.create()

    if request.method == "POST":
        action = request.POST.get("action", "save")
        enabled = request.POST.get("proxy_enabled") == "on"
        raw_url = request.POST.get("proxy_url", "").strip()
        try:
            validated = config.validate_proxy_url(raw_url)
            if enabled and not validated:
                raise config.ConfigError(
                    "Proxy URL is required when proxy mode is ON."
                )
            settings_obj.proxy_enabled = enabled
            settings_obj.proxy_url = validated or ""
            settings_obj.save()
            messages.success(request, "Proxy settings saved.")
        except config.ConfigError as exc:
            messages.error(request, str(exc))
            return redirect("proxy")

        if action == "test":
            try:
                me = telegram_api.get_me()
                messages.success(
                    request, f"Connection OK — @{me.get('username')}"
                )
            except Exception as exc:
                messages.error(request, f"Connection failed: {exc}")
        return redirect("proxy")

    proxy_description = config.describe_proxy()[1]
    return render(request, "panel/proxy.html", {
        "settings": settings_obj,
        "proxy_description": proxy_description,
        "watcher_running": bot.SERVICE.watcher_running(),
        "webhook_registered": bot._WEBHOOK_REGISTERED.is_set(),
        "section": "proxy",
    })


# -- polls ------------------------------------------------------------------


@basic_auth_required
def polls_view(request):
    if request.method == "POST":
        question = request.POST.get("question", "").strip()[:300]
        options = [
            line.strip()[:100]
            for line in request.POST.get("options", "").splitlines()
            if line.strip()
        ][:10]
        multi = request.POST.get("allows_multiple") == "on"

        if not question:
            messages.error(request, "A poll question is required.")
        elif len(options) < 2:
            messages.error(request, "Add at least two answer options.")
        else:
            poll = Poll.objects.create(
                question=question,
                options=options,
                allows_multiple_answers=multi,
            )
            _dispatch_async(dispatch_poll, poll.pk)
            messages.success(request, "Poll is being delivered.")
        return redirect("polls")

    polls = Poll.objects.order_by("-created_at")
    recipient_count = BotUser.objects.filter(
        is_blocked=False, awaiting_invite=False
    ).count()
    return render(request, "panel/polls.html", {
        "polls": polls,
        "recipient_count": recipient_count,
        "section": "polls",
    })


@basic_auth_required
def poll_detail_view(request, pk):
    poll = get_object_or_404(Poll, pk=pk)
    votes = list(
        PollVote.objects.filter(poll=poll)
        .select_related("user")
        .order_by("-voted_at")
    )
    counts = [0] * len(poll.options)
    voter_rows = []
    for vote in votes:
        chosen = []
        for idx in vote.option_ids or []:
            if isinstance(idx, int) and 0 <= idx < len(poll.options):
                counts[idx] += 1
                chosen.append(poll.options[idx])
        voter_rows.append({
            "user": vote.user,
            "chosen": ", ".join(chosen) or "—",
            "voted_jalali": _jalali(vote.voted_at),
        })

    total_interacted = len(votes)
    option_stats = [
        {
            "label": option,
            "count": counts[i],
            "pct": (
                round((counts[i] / total_interacted) * 100, 1)
                if total_interacted
                else 0
            ),
        }
        for i, option in enumerate(poll.options)
    ]
    return render(request, "panel/poll_detail.html", {
        "poll": poll,
        "option_stats": option_stats,
        "voter_rows": voter_rows,
        "total_interacted": total_interacted,
        "section": "polls",
    })


# -- notices ----------------------------------------------------------------


@basic_auth_required
def notices_view(request):
    if request.method == "POST":
        title = request.POST.get("title", "").strip()[:200]
        body = request.POST.get("body", "").strip()
        if not title or not body:
            messages.error(request, "Both a title and a message body are required.")
        else:
            notice = Notice.objects.create(title=title, body=body)
            _dispatch_async(dispatch_notice, notice.pk)
            messages.success(request, "Notice is being delivered.")
        return redirect("notices")

    notices = [
        {"obj": n, "created_jalali": _jalali(n.created_at)}
        for n in Notice.objects.order_by("-created_at")
    ]
    recipient_count = BotUser.objects.filter(
        is_blocked=False, awaiting_invite=False
    ).count()
    return render(request, "panel/notices.html", {
        "notices": notices,
        "recipient_count": recipient_count,
        "section": "notices",
    })