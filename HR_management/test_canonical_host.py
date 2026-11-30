from django.test import TestCase, override_settings

OLD = 'turnb-ats.azurewebsites.net'
NEW = 'talentdesk.turnb.com'


@override_settings(CANONICAL_HOST=NEW, ALLOWED_HOSTS=[OLD, NEW, 'testserver'])
class CanonicalHostRedirectTests(TestCase):
    def test_page_on_old_host_redirects_to_new_host_keeping_path_and_query(self):
        resp = self.client.get('/hr/candidates/?q=anna&page=2', HTTP_HOST=OLD)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], f'https://{NEW}/hr/candidates/?q=anna&page=2')

    def test_head_on_old_host_redirects(self):
        resp = self.client.head('/', HTTP_HOST=OLD)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], f'https://{NEW}/')

    def test_new_host_is_not_redirected(self):
        resp = self.client.get('/', HTTP_HOST=NEW)
        self.assertNotEqual(resp.get('Location', ''), f'https://{NEW}/')

    def test_api_on_old_host_is_not_redirected(self):
        # The CV Logic App POSTs to /api/cv/extract/ on the old host.
        resp = self.client.post('/api/cv/extract/', {}, HTTP_HOST=OLD)
        self.assertFalse(resp.get('Location', '').startswith(f'https://{NEW}'))

    def test_form_post_on_old_host_is_not_redirected(self):
        # Redirecting a POST would drop the submitted data.
        resp = self.client.post('/login/', {}, HTTP_HOST=OLD)
        self.assertFalse(resp.get('Location', '').startswith(f'https://{NEW}'))


@override_settings(CANONICAL_HOST='', ALLOWED_HOSTS=[OLD, NEW, 'testserver'])
class CanonicalHostDisabledTests(TestCase):
    def test_no_redirect_when_setting_is_blank(self):
        resp = self.client.get('/', HTTP_HOST=OLD)
        self.assertFalse(resp.get('Location', '').startswith(f'https://{NEW}'))
