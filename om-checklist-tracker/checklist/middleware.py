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
        login_path = reverse("login")

        if request.user.is_authenticated:
            now_ts = time.time()
            last_ts = request.session.get("_last_activity_ts")
            if last_ts is not None:
                try:
                    elapsed = now_ts - float(last_ts)
                except (TypeError, ValueError):
                    elapsed = 0.0
                if elapsed > idle_limit:
                    logout(request)
                    return redirect(login_path)
            request.session["_last_activity_ts"] = now_ts

        response = self.get_response(request)

        # Prevent BFCache/proxy caching on login and all authenticated HTML views
        is_html = "text/html" in (response.get("Content-Type") or "")
        if is_html and (request.path == login_path or request.user.is_authenticated):
            response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0, private"
            response["Pragma"] = "no-cache"
            response["Expires"] = "0"

        return response
