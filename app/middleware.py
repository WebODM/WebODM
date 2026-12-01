from django.utils.cache import add_never_cache_headers


class CacheControlMiddleware:
    """
    Make sure every response has a Cache-Control header (default to no cache)
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)

        if not response.has_header('Cache-Control'):
            add_never_cache_headers(response)

        return response
