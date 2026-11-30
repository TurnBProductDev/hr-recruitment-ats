from django.conf import settings
from django.http import HttpResponseRedirect


class CanonicalHostMiddleware:
    """Send page views on any other host to settings.CANONICAL_HOST.

    Used so people who open the old turnb-ats.azurewebsites.net address land on
    talentdesk.turnb.com, and links the app builds into emails use the TurnB
    domain. Off when CANONICAL_HOST is blank (local runs, tests).

    Only GET/HEAD are redirected: redirecting a POST would drop the submitted
    form. /api/ is never redirected because the CV Logic App POSTs to
    /api/cv/extract/ on the old host. 302 (not 301) so browsers don't cache it
    permanently and the redirect can be switched off by blanking the setting.
    """
    SKIP_PREFIXES = ('/api/',)

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        canonical = getattr(settings, 'CANONICAL_HOST', '')
        if (canonical
                and request.method in ('GET', 'HEAD')
                and not request.path.startswith(self.SKIP_PREFIXES)
                and request.get_host().split(':')[0].lower() != canonical.lower()):
            return HttpResponseRedirect(f'https://{canonical}{request.get_full_path()}')
        return self.get_response(request)


class NoCacheForAuthenticatedMiddleware:
    """Stop the browser caching logged-in / staff pages.

    Without this the browser's back button can show a protected page after
    logout, and edits can appear "not saved" because a stale cached page is
    shown. We send no-store on authenticated requests and the HR/admin areas.
    """
    PROTECTED_PREFIXES = ('/hr/', '/admin/')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        is_protected = (getattr(request, 'user', None) and request.user.is_authenticated) \
            or request.path.startswith(self.PROTECTED_PREFIXES)
        if is_protected:
            response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
            response['Pragma'] = 'no-cache'
            response['Expires'] = '0'
        return response
