from django.test import Client

from .classes import BootTestCase

class TestCacheHeaders(BootTestCase):

    def setUp(self):
        pass

    def tearDown(self):
        pass

    def assertNeverCached(self, res):
        self.assertTrue(res.has_header('Cache-Control'))
        directives = [d.strip() for d in res['Cache-Control'].split(',')]
        for d in ['max-age=0', 'no-cache', 'no-store', 'must-revalidate', 'private']:
            self.assertTrue(d in directives)

    def test_cache_headers(self):
        c = Client()

        # Redirects
        res = c.get('/dashboard/')
        self.assertEqual(res.status_code, 302)
        self.assertNeverCached(res)

        # Login
        res = c.get('/login/')
        self.assertEqual(res.status_code, 200)
        self.assertNeverCached(res)

        # Not found
        res = c.get('/test404/')
        self.assertEqual(res.status_code, 404)
        self.assertNeverCached(res)

        # API (unauth and auth)
        res = c.get('/api/projects/')
        self.assertNeverCached(res)

        c.login(username="testuser", password="test1234")

        res = c.get('/api/projects/')
        self.assertEqual(res.status_code, 200)
        self.assertNeverCached(res)

        # Dashboard
        res = c.get('/dashboard/')
        self.assertEqual(res.status_code, 200)
        self.assertNeverCached(res)

