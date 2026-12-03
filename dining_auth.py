"""
dining_auth.py

Authentication against the Sharif dining site and the HTTP helpers that use
the shared session.

The requests.Session is not thread-safe, so every use of it is serialised
through a re-entrant lock: the watcher thread and the bot's /check and
/refresh workers can share one session safely. Re-login is double-checked so
only one thread logs in.
"""

import json
import logging
import threading
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

import config
import notify
import state


logger = logging.getLogger("foodPlanChecker.auth")


BASE_URL = "https://setad.dining.sharif.edu"
LOGIN_PAGE = f"{BASE_URL}/index.rose"
LOGIN_URL = f"{BASE_URL}/j_security_check"

# The reservation page/form endpoint supplied in the cURL request.
RESERVATION_URL = (
    f"{BASE_URL}/nurture/user/multi/reserve/reserve.rose"
)

# (connect, read) timeout for every request.
TIMEOUT = (5, 15)

LOGIN_MAX_FAILURES = 3
LOGIN_COOLDOWN_SECONDS = 600.0


class DiningAuth:
    """Manages the single long-lived session and the login CSRF token."""

    def __init__(self):
        self.username, self.password = config.dining_credentials()

        # One Session object lives for the whole process lifetime.
        self.session = self._create_session()
        # Re-entrant so login() can call get_csrf_token() while holding it.
        self._lock = threading.RLock()
        # Bumped after every successful login; used to double-check whether
        # another thread already renewed the session.
        self._session_generation = 0
        self._consecutive_login_failures = 0
        self._login_blocked_until = 0.0
        self._load_session()

    def _create_session(self):
        session = requests.Session()
        session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64; rv:161.0) "
                "Gecko/20100101 Firefox/161.0"
            ),
            "Accept": (
                "text/html,application/xhtml+xml,"
                "application/xml;q=0.9,*/*;q=0.8"
            ),
        })
        return session

    def _load_session(self):
        try:
            payload = json.loads(
                state.session_file().read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            logger.warning("Could not read persisted session: %s", exc)
            return

        state.load_cookies_into_session(self.session, payload)
        logger.info("Loaded persisted session cookies")

    def _save_session(self):
        try:
            state.atomic_write_json(
                state.session_file(),
                state.cookies_to_json(self.session),
            )
        except OSError as exc:
            logger.warning("Could not persist session cookies: %s", exc)
            return

        logger.info("Persisted session cookies")

    @staticmethod
    def _looks_like_login_page(response):
        """Detect a login form even when the server responds with HTTP 200."""
        if response is None:
            return True

        soup = BeautifulSoup(response.text, "html.parser")

        password_input = soup.find("input", {"name": "password"})
        login_form = soup.find(
            "form",
            action=lambda value: value and "j_security_check" in value
        )

        final_path = urlparse(response.url).path.rstrip("/")

        return bool(
            password_input
            or login_form
            or final_path == "/index.rose"
        )

    def get_csrf_token(self):
        with self._lock:
            response = self.session.get(LOGIN_PAGE, timeout=TIMEOUT)
            response.raise_for_status()

            soup = BeautifulSoup(response.text, "html.parser")
            csrf = soup.find("input", {"name": "_csrf"})

            if not csrf or not csrf.get("value"):
                raise RuntimeError("Login CSRF token was not found")

            return csrf["value"]

    def login(self):
        """Log in, serialised so only one thread touches the session."""
        with self._lock:
            return self._login_locked()

    def _login_locked(self):
        now = time.monotonic()
        if now < self._login_blocked_until:
            remaining = int(self._login_blocked_until - now)
            raise RuntimeError(
                f"Login temporarily disabled for {remaining}s "
                "after repeated failures"
            )

        try:
            # Reuse the same Session object; only clear stale cookies.
            self.session.cookies.clear()
            csrf_token = self.get_csrf_token()

            payload = {
                "_csrf": csrf_token,
                "username": self.username,
                "password": self.password,
                "login": "",
            }

            response = self.session.post(
                LOGIN_URL,
                data=payload,
                headers={
                    "Origin": BASE_URL,
                    "Referer": LOGIN_PAGE,
                },
                timeout=TIMEOUT,
                allow_redirects=True,
            )
            response.raise_for_status()

            if not self.session.cookies.get("JSESSIONID"):
                raise RuntimeError("The server did not issue a JSESSIONID")

            if self._looks_like_login_page(response):
                raise RuntimeError("Login was rejected or did not complete")

        except Exception:
            self._consecutive_login_failures += 1
            logger.error(
                "Login failed (%s/%s)",
                self._consecutive_login_failures,
                LOGIN_MAX_FAILURES,
            )

            if self._consecutive_login_failures >= LOGIN_MAX_FAILURES:
                self._login_blocked_until = (
                    time.monotonic() + LOGIN_COOLDOWN_SECONDS
                )
                self._consecutive_login_failures = 0
                logger.error(
                    "Login disabled for %ss after repeated failures",
                    int(LOGIN_COOLDOWN_SECONDS),
                )
                notify.broadcast(
                    "خطا در ورود به سامانه",
                    (
                        f"ورود به سامانه {LOGIN_MAX_FAILURES} بار پشت سر هم "
                        "ناموفق بود. تلاش برای ۱۰ دقیقه متوقف شد."
                    ),
                    priority=3,
                    tags=["warning"],
                )
            raise

        self._consecutive_login_failures = 0
        self._login_blocked_until = 0.0
        self._session_generation += 1
        self._save_session()
        return self.session

    def get_session(self):
        """Return the single long-lived session."""
        return self.session


def extract_form_payload(form):
    """
    Collect the current form fields, preserving repeated names.
    Unchecked checkboxes/radio buttons are omitted as browsers do.
    """
    payload = []

    for element in form.find_all(["input", "select", "textarea"]):
        name = element.get("name")

        if not name or element.has_attr("disabled"):
            continue

        if element.name == "input":
            input_type = element.get("type", "text").lower()

            if input_type in {
                "submit", "button", "image", "reset", "file"
            }:
                continue

            if input_type in {"checkbox", "radio"}:
                if not element.has_attr("checked"):
                    continue

            payload.append((name, element.get("value", "")))

        elif element.name == "select":
            options = element.find_all("option")
            selected = [
                option for option in options
                if option.has_attr("selected")
            ]

            if not selected and options:
                selected = [options[0]]

            for option in selected:
                payload.append((
                    name,
                    option.get("value", option.get_text(strip=True)),
                ))

        elif element.name == "textarea":
            payload.append((name, element.get_text()))

    return payload


def request_with_relogin(auth, method, url, **kwargs):
    """
    Perform one request; on a login page, re-login once and retry.

    Every session use is serialised by ``auth._lock``. The re-login is
    double-checked: if another thread already renewed the session while this
    one waited for the lock, the request is simply retried.
    """
    kwargs.setdefault("timeout", TIMEOUT)
    kwargs.setdefault("allow_redirects", True)

    with auth._lock:
        generation = auth._session_generation
        response = auth.get_session().request(method, url, **kwargs)

    if not auth._looks_like_login_page(response):
        return response

    with auth._lock:
        if auth._session_generation == generation:
            logger.info("Session expired; logging in again")
            auth.login()
        else:
            logger.info("Session already renewed by another thread")

        return auth.get_session().request(method, url, **kwargs)


def fetch_self_options(auth):
    """Fetch the dining-hall options from the reservation page."""
    response = request_with_relogin(auth, "GET", RESERVATION_URL)
    response.raise_for_status()

    if auth._looks_like_login_page(response):
        raise RuntimeError("Session expired while loading the reservation page")

    soup = BeautifulSoup(response.text, "html.parser")
    combo = soup.find("select", {"name": "selectedSelfDefIdCombo"})
    if combo is None:
        raise RuntimeError("Dining hall list was not found")

    selfs = []
    seen_khowabgah = False
    target_khowabgah_id = None
    
    # First pass to find the target id for "خوابگاه – شهید حیدرتاش (برادران" or similar containing شهید حیدرتاش
    for option in combo.find_all("option"):
        self_id = (option.get("value") or "").strip()
        raw_name = option.get_text(" ", strip=True).replace("\xa0", " ")
        name = state.clean_self_name(raw_name)
        if "شهید حیدرتاش" in name and "خوابگاه" in name:
            target_khowabgah_id = self_id
            break

    for option in combo.find_all("option"):
        self_id = (option.get("value") or "").strip()
        # Keep the display name close to the original (preserve ZWNJ), only
        # dropping the trailing " - <id>".
        raw_name = option.get_text(" ", strip=True).replace("\xa0", " ")
        name = state.clean_self_name(raw_name)
        if not self_id or not name:
            continue
        
        if "خوابگاه" in name:
            if target_khowabgah_id and self_id != target_khowabgah_id:
                continue
            if not seen_khowabgah:
                seen_khowabgah = True
                selfs.append({"id": target_khowabgah_id or self_id, "name": "خوابگاه ها"})
            continue
            
        selfs.append({"id": self_id, "name": name})

    if not selfs:
        raise RuntimeError("Dining hall list was empty")

    return selfs


def get_selfs(auth, refresh=False):
    """Return cached dining halls, fetching and caching them when needed."""
    if not refresh:
        cached = state.load_selfs()
        if cached:
            return cached

    selfs = fetch_self_options(auth)
    try:
        state.save_selfs(selfs)
        logger.info("Cached %s dining halls", len(selfs))
    except OSError as exc:
        logger.warning("Could not cache dining halls: %s", exc)
    return selfs


def load_next_week(auth, self_id=None):
    """
    Load the reservation form and invoke its showNextWeek action for one
    dining hall. No reservation/save action is submitted.
    """
    response = request_with_relogin(auth, "GET", RESERVATION_URL)
    response.raise_for_status()

    if auth._looks_like_login_page(response):
        raise RuntimeError("Session expired while loading the reservation page")

    soup = BeautifulSoup(response.text, "html.parser")

    form = soup.find("form", {"id": "resFinalform"})
    if form is None:
        # Fall back to the form whose action points to reserve.rose.
        form = soup.find(
            "form",
            action=lambda value: value and "reserve.rose" in value
        )

    if form is None:
        raise RuntimeError("Reservation form was not found")

    payload = extract_form_payload(form)

    # Mirror the page's selfChanged() handler: the hidden selectedSelfDefId
    # must match the dining-hall combo, otherwise the server renders the
    # "select a dining hall" message instead of the food grid.
    payload = [
        (name, value)
        for name, value in payload
        if name != "selectedSelfDefId"
    ]

    if self_id is not None:
        selected_self_id = str(self_id)
    else:
        selected_self_id = ""
        self_combo = form.find("select", {"name": "selectedSelfDefIdCombo"})
        if self_combo is not None:
            selected_option = (
                self_combo.find("option", selected=True)
                or self_combo.find("option")
            )
            if selected_option is not None:
                selected_self_id = selected_option.get("value", "")

    payload.append(("selectedSelfDefId", selected_self_id))

    # Navigate to the next week; do not invoke saveAndShowNextWeek/doReserve.
    payload.append(("method:showNextWeek", "Submit"))

    action = form.get("action") or RESERVATION_URL
    post_url = urljoin(response.url, action)

    next_response = request_with_relogin(
        auth,
        "POST",
        post_url,
        data=payload,
        headers={"Referer": response.url},
    )
    next_response.raise_for_status()

    if auth._looks_like_login_page(next_response):
        raise RuntimeError("Session expired while loading next week's plan")

    return next_response.text
