import time

from django.conf import settings
from django.contrib.auth import logout
from django.shortcuts import redirect
from django.urls import reverse


class SessionSecurityMiddleware:
    """
    1. Enforce a strict idle session timeout (default 15 minutes / 900s) so closing
       or leaving the site idle automatically signs out both Users and Admins.
    2. Prevent Browser Back-Forward Cache (BFCache) from serving stale /login/ or
       authenticated pages when pressing Back.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        idle_limit = getattr(settings, "SESSION_IDLE_TIMEOUT_SECONDS", 900)
        throttle_sec = getattr(settings, "SESSION_ACTIVITY_THROTTLE_SECONDS", 60)
        login_path = reverse("login")

        if request.user.is_authenticated:
            now_ts = time.time()
            last_ts = request.session.get("_last_activity_ts")
            should_refresh = last_ts is None
            if last_ts is not None:
                try:
                    elapsed = now_ts - float(last_ts)
                except (TypeError, ValueError):
                    elapsed = 0.0
                    should_refresh = True
                if elapsed > idle_limit:
                    logout(request)
                    return redirect(login_path)
                if elapsed >= throttle_sec:
                    should_refresh = True
            if should_refresh:
                request.session["_last_activity_ts"] = now_ts

        response = self.get_response(request)

        # Prevent BFCache/proxy caching on login and all authenticated HTML views
        is_html = "text/html" in (response.get("Content-Type") or "")
        if is_html and (request.path == login_path or request.user.is_authenticated):
            response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0, private"
            response["Pragma"] = "no-cache"
            response["Expires"] = "0"

        return response
