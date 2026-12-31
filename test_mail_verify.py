import unittest
from mail_verify import verification_links


class VerificationLinkTests(unittest.TestCase):
    def test_official_link_and_html_entities(self):
        links = verification_links('<a href="https://echotik.live/api/v1/email/verify/123/abc?email=a%40b.com&amp;nonce=test">Verify Email Address</a>')
        self.assertEqual(len(links), 1)
        self.assertIn('&nonce=test', links[0]['url'])

    def test_lookalike_domains_and_unrelated_links_are_excluded(self):
        html = ('<a href="https://echotik.live.evil.example/verify">Verify Email</a>'
                '<a href="https://evil.example/verify">Verify Email</a>'
                '<a href="https://echotik.live/">Home</a>')
        self.assertEqual(verification_links(html), [])

    def test_insecure_and_userinfo_urls_are_excluded(self):
        html = ('<a href="http://echotik.live/verify">Verify</a>'
                '<a href="https://user@echotik.live/verify">Verify</a>')
        self.assertEqual(verification_links(html), [])

    def test_duplicate_anchor_and_text_link_are_deduplicated(self):
        anchor = '<a href="https://echotik.live/email/verify?nonce=test">Verify Email</a>'
        self.assertEqual(len(verification_links(anchor + anchor)), 1)


if __name__ == '__main__':
    unittest.main()
