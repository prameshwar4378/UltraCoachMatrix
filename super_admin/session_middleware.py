from .session_security import capture_session_metadata


class SessionSecurityMetadataMiddleware:
    skip_prefixes = ("/static/", "/media/", "/api/", "/favicon.ico", "/home/api/")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info
        if (
            not path.startswith(self.skip_prefixes)
            and request.headers.get("X-Requested-With") != "XMLHttpRequest"
        ):
            capture_session_metadata(request)
        return self.get_response(request)
