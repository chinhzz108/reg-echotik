import unittest
from flow_state import classify, otp_indices


class FlowStateTests(unittest.TestCase):
    def test_redirect_is_not_success(self):
        self.assertEqual(classify({'text': 'TikTok analytics dashboard'}), 'review')

    def test_preexisting_login_is_not_new_registration(self):
        self.assertEqual(classify({'text': '', 'authenticated': True}), 'review')

    def test_post_submission_authenticated_state(self):
        self.assertEqual(classify({'text': '', 'authenticated': True}, submitted=True), 'review')

    def test_unverified_account_is_never_success(self):
        self.assertEqual(classify({'text': 'Registration successful', 'email_unverified': True,
                                   'dashboard': True, 'account_matches': True}), 'email_link')
        self.assertEqual(classify({'text': '', 'api_user_unverified': True,
                                   'dashboard': True, 'account_matches': True}), 'email_link')
        self.assertEqual(classify({'text': 'Oops, something went wrong. Email verify failed.'}), 'verify_failed')

    def test_dashboard_must_match_selected_account(self):
        self.assertEqual(classify({'text': '', 'dashboard': True, 'account_matches': False}), 'review')
        self.assertEqual(classify({'text': '', 'dashboard': True, 'account_matches': True}), 'success')
        self.assertEqual(classify({'text': '', 'api_platform': True, 'account_matches': True}), 'success')

    def test_onboarding_has_its_own_state(self):
        self.assertEqual(classify({'text': 'Welcome', 'onboarding': True}), 'onboarding')

    def test_explicit_success(self):
        self.assertEqual(classify({'text': 'Registration successful'}), 'registered')

    def test_existing_email_variants(self):
        for text in ('Email already registered', 'The email has already been taken.', 'Account already exists', '邮箱已注册'):
            self.assertEqual(classify({'text': text, 'signup_form': True}), 'existing')
        self.assertEqual(classify({'text': '', 'existing_account': True, 'signup_form': True}), 'existing')

    def test_abnormal_signup_error_has_its_own_blocked_stage(self):
        self.assertEqual(classify({'text': 'Abnormal request, please try again', 'signup_form': True}, submitted=True), 'signup_abnormal')
        self.assertEqual(classify({'text': '', 'signup_form': True, 'signup_abnormal': True}, submitted=True), 'signup_abnormal')
        # Existing email still takes precedence over abnormal text.
        self.assertEqual(classify({'text': 'Email already registered', 'signup_form': True, 'signup_abnormal': True}, submitted=True), 'existing')

    def test_login_form_and_login_errors(self):
        self.assertEqual(classify({'text': 'Welcome to EchoTik', 'login_form': True}), 'login')
        self.assertEqual(classify({'text': 'Incorrect email or password', 'login_form': True}), 'login_failed')
        self.assertEqual(classify({'text': '', 'login_form': True, 'login_failed': True}), 'login_failed')
        self.assertEqual(classify({'text': '', 'login_required': True}), 'login_required')

    def test_visible_captcha_has_its_own_stage(self):
        self.assertEqual(classify({'text': '', 'captcha': True, 'signup_form': True}), 'captcha')

    def test_visible_captcha_blocks_stale_states_and_navigation(self):
        for stale in ({'existing_account': True}, {'onboarding': True},
                      {'email_unverified': True}, {'dashboard': True, 'account_matches': True}):
            self.assertEqual(classify({'text': '', 'captcha': True, **stale}), 'captcha')

    def test_invite_and_captcha_fields_are_excluded(self):
        inputs = [{'index': 1, 'id': 'register-invite-code'},
                  {'index': 2, 'id': 'captcha-verification-code'},
                  {'index': 3, 'id': 'register-password'}]
        self.assertEqual(otp_indices(inputs, 'Verification code'), [])

    def test_single_email_verification_field(self):
        self.assertEqual(otp_indices([{'index': 3, 'id': 'email-verification-code'}], 'Check your inbox'), [3])

    def test_split_verification_fields(self):
        inputs = [{'index': i, 'type': 'tel', 'maxlength': 1} for i in range(6)]
        self.assertEqual(otp_indices(inputs, 'Enter verification code'), list(range(6)))


if __name__ == '__main__':
    unittest.main()
