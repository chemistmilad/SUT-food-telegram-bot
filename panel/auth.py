import base64
import hmac
from functools import wraps
from django.http import HttpResponse
import config


def basic_auth_required(view_func):
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        expected_user = config.panel_username()
        expected_pass = config.panel_password()
        if not expected_pass:
            return HttpResponse(
                "PANEL_PASSWORD is not configured in .env", status=503
            )

        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        if auth_header.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
                username, password = decoded.split(":", 1)
                user_ok = hmac.compare_digest(
                    username.encode("utf-8"), expected_user.encode("utf-8")
                )
                pass_ok = hmac.compare_digest(
                    password.encode("utf-8"), expected_pass.encode("utf-8")
                )
                if user_ok and pass_ok:
                    return view_func(request, *args, **kwargs)
            except Exception:
                pass

        resp = HttpResponse("Unauthorized", status=401)
        resp["WWW-Authenticate"] = 'Basic realm="Sharif Food Panel"'
        return resp

    return _wrapped