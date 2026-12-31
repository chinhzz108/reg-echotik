"""Conservative registration, login, verification and API state detection."""
import re

EXISTING_RE = re.compile(
    r'account\s+already\s+exists'
    r'|email\s+(?:address\s+)?(?:is\s+|has\s+)?already\s+(?:registered|in\s+use|been\s+taken|been\s+registered|been\s+used|exists?)'
    r'|the\s+email\s+has\s+already\s+been\s+taken'
    r'|user\s+already\s+exists'
    r'|this\s+email\s+is\s+already\s+(?:registered|in\s+use|taken)'
    r'|already\s+registered'
    r'|\u90ae\u7bb1\u5df2(?:\u88ab)?\u6ce8\u518c|\u90ae\u7bb1\u5df2\u5b58\u5728|\u8d26\u53f7\u5df2\u5b58\u5728|\u7528\u6237\u5df2\u5b58\u5728',
    re.I,
)

LOGIN_ERROR_RE = re.compile(
    r'incorrect\s+(?:email\s+or\s+)?password'
    r'|invalid\s+(?:email|credentials|password)'
    r'|wrong\s+password'
    r'|email\s+or\s+password\s+is\s+incorrect'
    r'|password\s+(?:is\s+)?incorrect'
    r'|account\s+(?:does\s+not|doesn\'t)\s+exist'
    r'|user\s+(?:not\s+found|does\s+not\s+exist)'
    r'|\u5bc6\u7801\u9519\u8bef|\u8d26\u53f7\u6216\u5bc6\u7801\u9519\u8bef|\u7528\u6237\u4e0d\u5b58\u5728',
    re.I,
)

REGISTERED_RE = re.compile(
    r'(?:registration|sign\s*up|account\s+creation)\s+(?:was\s+)?successful'
    r'|successfully\s+(?:registered|created\s+(?:your\s+)?account)'
    r'|\u6ce8\u518c\u6210\u529f',
    re.I,
)

VERIFY_FAILED_RE = re.compile(
    r'email\s+verify\s+failed'
    r'|verification\s+link\s+(?:is\s+)?(?:invalid|expired)'
    r'|link\s+has\s+expired'
    r'|\u9a8c\u8bc1\u5931\u8d25|\u94fe\u63a5\u5df2\u5931\u6548',
    re.I,
)

ABNORMAL_SIGNUP_RE = re.compile(
    r'\babnormal\b'
    r'|request\s+(?:failed|error|timeout)'
    r'|network\s+(?:error|anomaly|exception)'
    r'|system\s+(?:error|busy|anomaly)'
    r'|please\s+try\s+again(?:\s+later)?'
    r'|something\s+went\s+wrong'
    r'|\u5f02\u5e38|\u8bf7\u7a0d\u540e\u91cd\u8bd5|\u7f51\u7edc\u9519\u8bef',
    re.I,
)


class AutoSteps:
    """Schedule actions once, including one explicitly requested abnormal retry."""

    def __init__(self, auto_submit=True, auto_login=True, auto_api=True, auto_captcha=True):
        self.auto_submit = auto_submit
        self.auto_login = auto_login
        self.auto_api = auto_api
        self.auto_captcha = auto_captcha
        self.attempted = set()
        self.email_attempts = 0

    def next_action(self, probe, submitted=False, login_submitted=False, api_fetched=False):
        stage = probe.get('stage')
        if stage == 'form':
            action = 'submit' if self.auto_submit and probe.get('password_ready') and not submitted else None
        elif stage == 'signup_abnormal':
            limited = '429' in str(probe.get('abnormal_error', ''))
            blocked = (probe.get('captcha_started') or probe.get('captcha_api_accepted')
                       or probe.get('captcha_answer_accepted') or probe.get('signup_retry_allowed') is False)
            action = 'retry_submit' if self.auto_submit and probe.get('password_ready') and not limited and not blocked else None
        elif stage == 'captcha':
            action = 'solve_captcha' if self.auto_captcha else None
        elif stage in ('existing', 'login_required'):
            action = 'switch_to_login' if self.auto_login else None
        elif stage == 'login':
            action = 'login' if self.auto_login and probe.get('login_password_ready') and not login_submitted else None
        elif stage == 'onboarding':
            action = 'profile'
        elif stage == 'email_link':
            action = 'email'
        elif stage == 'success':
            action = 'fetch_api' if self.auto_api and not api_fetched else None
        else:
            action = None
        if action is None or action in self.attempted:
            return None
        self.attempted.add(action)
        if action == 'email':
            self.email_attempts += 1
        return action

    def allow_email_retry(self, max_attempts=2):
        if self.email_attempts < max_attempts:
            self.attempted.discard('email')
            return True
        return False

    def retry_followup(self):
        # Resume must not click Sign Up again after a timeout or CAPTCHA.
        self.attempted.difference_update(('profile', 'email', 'fetch_api', 'switch_to_login', 'login'))


def classify(probe, submitted=False):
    text = probe.get('text', '')
    # A visible challenge blocks all navigation, including stale API/toast states.
    if probe.get('captcha'):
        return 'captcha'
    if probe.get('verify_failed') or VERIFY_FAILED_RE.search(text):
        return 'verify_failed'
    if probe.get('email_unverified') or probe.get('api_user_unverified'):
        return 'email_link'
    if probe.get('onboarding'):
        return 'onboarding'
    if (
        (probe.get('dashboard') or probe.get('api_platform'))
        and probe.get('account_matches')
        and not probe.get('signup_form')
        and not probe.get('login_form')
    ):
        return 'success'
    if probe.get('existing_account') or EXISTING_RE.search(text):
        return 'existing'
    if probe.get('login_failed') or (probe.get('login_form') and LOGIN_ERROR_RE.search(text)):
        return 'login_failed'
    if probe.get('login_form'):
        return 'login'
    if probe.get('login_required'):
        return 'login_required'
    if REGISTERED_RE.search(text):
        return 'registered'
    if probe.get('otp_indices'):
        return 'otp'
    if probe.get('signup_form') and (probe.get('signup_abnormal') or (submitted and ABNORMAL_SIGNUP_RE.search(text))):
        return 'signup_abnormal'
    if probe.get('signup_form'):
        return 'form'
    return 'review'


def otp_indices(inputs, text):
    result = []
    digits = []
    for item in inputs:
        hint = ' '.join(str(item.get(key, '')) for key in ('id', 'name', 'placeholder', 'autocomplete', 'label'))
        if re.search('captcha|invite|password', hint, re.I):
            continue
        if re.search('email', hint, re.I) and not re.search('verification|otp|one-time', hint, re.I):
            continue
        if re.search(r'one-time-code|otp|verification|verify|(?:^|[ _-])code(?:$|[ _-])', hint, re.I):
            result.append(item['index'])
        if item.get('maxlength') == 1 and item.get('type') in ('text', 'number', 'tel'):
            digits.append(item['index'])
    if len(result) == 1:
        return result
    if 4 <= len(digits) <= 8 and re.search('verification|verify|check your inbox|code|\u9a8c\u8bc1\u7801', text, re.I):
        return digits
    return []
