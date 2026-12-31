import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import mail_otp


def message(content='Your verification code is 123456', date='2026-12-30T04:00:00Z'):
    return {'id': 'test/id', 'subject': 'EchoTik verification',
            'from': {'emailAddress': {'address': 'noreply@echotik.live'}},
            'receivedDateTime': date, 'body': {'content': content}}


class MailOtpTests(unittest.TestCase):
    def test_html_verification_code(self):
        self.assertEqual(mail_otp.extract_code(message('<p>Verification code:</p><b>123456</b>')), '123456')

    def test_other_sender_and_subject_are_excluded(self):
        msg = message()
        msg['subject'] = 'Other service verification'
        msg['from']['emailAddress']['address'] = 'someone@example.net'
        self.assertIsNone(mail_otp.extract_code(msg))

    def test_lookalike_domain_is_excluded(self):
        msg = message()
        msg['subject'] = 'Verification'
        msg['from']['emailAddress']['address'] = 'noreply@echotik.live.example.net'
        self.assertFalse(mail_otp.is_echotik(msg))

    def test_ambiguous_codes_are_not_guessed(self):
        self.assertIsNone(mail_otp.extract_code(message('123456 or 654321')))

    def test_stale_email_is_not_read(self):
        since = datetime(2026, 12, 30, 4, 1, tzinfo=timezone.utc)
        with patch.object(mail_otp, 'recent_headers', return_value=[message()]), patch.object(mail_otp, 'request_json') as request:
            self.assertIsNone(mail_otp.find_otp('fake-token', since))
            request.assert_not_called()

    def test_new_message_code_and_safe_message_id(self):
        since = datetime(2026, 12, 30, 3, 59, tzinfo=timezone.utc)
        with patch.object(mail_otp, 'recent_headers', return_value=[message()]), patch.object(mail_otp, 'request_json', return_value=message()) as request:
            self.assertEqual(mail_otp.find_otp('fake-token', since), '123456')
            self.assertIn('test%2Fid?', request.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
