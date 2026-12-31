import unittest
from flow_state import AutoSteps


class AutoStepsTests(unittest.TestCase):
    def test_ready_form_starts_signup_without_a_manual_command(self):
        steps = AutoSteps()
        probe = {'stage': 'form', 'password_ready': True}
        self.assertEqual(steps.next_action(probe), 'submit')
        self.assertIsNone(steps.next_action(probe))

    def test_waits_for_a_valid_password_then_submits(self):
        steps = AutoSteps()
        self.assertIsNone(steps.next_action({'stage': 'form', 'password_ready': False}))
        self.assertEqual(steps.next_action({'stage': 'form', 'password_ready': True}), 'submit')

    def test_manual_mode_leaves_signup_but_continues_onboarding(self):
        steps = AutoSteps(auto_submit=False)
        self.assertIsNone(steps.next_action({'stage': 'form', 'password_ready': True}))
        self.assertEqual(steps.next_action({'stage': 'onboarding'}), 'profile')

    def test_previously_submitted_form_is_not_submitted_again(self):
        self.assertIsNone(AutoSteps().next_action({'stage': 'form', 'password_ready': True}, submitted=True))

    def test_abnormal_signup_allows_exactly_one_extra_click_as_requested(self):
        steps = AutoSteps()
        probe = {'stage': 'signup_abnormal', 'password_ready': True}
        self.assertEqual(steps.next_action(probe, submitted=True), 'retry_submit')
        for _ in range(5):
            self.assertIsNone(steps.next_action(probe, submitted=True))
        steps.retry_followup()
        self.assertIsNone(steps.next_action(probe, submitted=True))

    def test_zip_captcha_solver_schedules_once_and_can_be_disabled(self):
        steps = AutoSteps()
        self.assertEqual(steps.next_action({'stage': 'captcha'}), 'solve_captcha')
        self.assertIsNone(steps.next_action({'stage': 'captcha'}))
        steps.retry_followup()
        self.assertIsNone(steps.next_action({'stage': 'captcha'}))
        self.assertIsNone(AutoSteps(auto_captcha=False).next_action({'stage': 'captcha'}))

    def test_post_captcha_rejection_never_schedules_another_signup(self):
        for flag in ('captcha_started', 'captcha_answer_accepted', 'captcha_api_accepted'):
            probe = {'stage': 'signup_abnormal', 'password_ready': True, flag: True}
            self.assertIsNone(AutoSteps().next_action(probe, submitted=True))
        self.assertIsNone(AutoSteps().next_action({'stage': 'signup_abnormal', 'password_ready': True,
                                                 'signup_retry_allowed': False}, submitted=True))

    def test_resume_does_not_repeat_an_attempted_signup(self):
        steps = AutoSteps()
        steps.next_action({'stage': 'form', 'password_ready': True})
        steps.retry_followup()
        self.assertIsNone(steps.next_action({'stage': 'form', 'password_ready': True}))

    def test_existing_account_switches_to_login_then_logs_in_once(self):
        steps = AutoSteps()
        self.assertEqual(steps.next_action({'stage': 'existing'}), 'switch_to_login')
        self.assertIsNone(steps.next_action({'stage': 'existing'}))
        self.assertIsNone(steps.next_action({'stage': 'login', 'login_password_ready': False}))
        self.assertEqual(steps.next_action({'stage': 'login', 'login_password_ready': True}), 'login')
        self.assertIsNone(steps.next_action({'stage': 'login', 'login_password_ready': True}))
        self.assertIsNone(steps.next_action({'stage': 'login', 'login_password_ready': True}, login_submitted=True))

    def test_verified_dashboard_fetches_api_once_then_stops(self):
        steps = AutoSteps()
        self.assertEqual(steps.next_action({'stage': 'success'}, api_fetched=False), 'fetch_api')
        self.assertIsNone(steps.next_action({'stage': 'success'}, api_fetched=False))
        self.assertIsNone(AutoSteps().next_action({'stage': 'success'}, api_fetched=True))

    def test_followup_retries_remain_available(self):
        steps = AutoSteps()
        for stage, action in [('onboarding', 'profile'), ('email_link', 'email'), ('success', 'fetch_api')]:
            self.assertEqual(steps.next_action({'stage': stage}), action)
            self.assertIsNone(steps.next_action({'stage': stage}))
        steps.retry_followup()
        self.assertEqual(steps.next_action({'stage': 'email_link'}), 'email')
        self.assertEqual(steps.next_action({'stage': 'success'}, api_fetched=False), 'fetch_api')

    def test_challenge_review_and_login_failed_do_not_submit(self):
        steps = AutoSteps()
        for stage in ('captcha_failed', 'review', 'login_failed', 'registered'):
            self.assertIsNone(steps.next_action({'stage': stage, 'password_ready': True, 'login_password_ready': True}))


if __name__ == '__main__':
    unittest.main()
