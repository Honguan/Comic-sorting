"""HTTP helpers shared by the upload and notification clients; no UI imports."""
from urllib.request import HTTPRedirectHandler


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Do not forward a private topic or bearer token to a redirected host.
