"""Which form questions are sensitive, and which FixedAnswers key answers them. Code only.

Spec 7.8 / A1.2: the ATS flags some questions (Greenhouse `compliance`), but a work-authorization
or salary question is often an ordinary custom question, so every field label is classified here.
A field is sensitive when the ATS says so OR a rule below matches; a model can never clear it.
Sensitive fields are filled only from FixedAnswers; a missing answer leaves them blank and red.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Kind:
    name: str
    key: str  # FixedAnswers key that answers it
    sensitive: bool = True


# Order matters: the first match wins, so the narrower rules come first.
_RULES: list[tuple[re.Pattern[str], Kind]] = [
    (re.compile(p, re.I), k)
    for p, k in (
        (
            r"(credit|debit) card|card number|\bcvv\b|\bcvc\b|card security|one[- ]time (code|password)"
            r"|\botp\b|verification code|\biban\b|routing number|bank account|account number"
            r"|\bifsc\b|\bswift (code|bic)",
            Kind("financial", "extra.financial"),
        ),
        (
            r"opt[- ]?in|consent|\bagree\b|acknowledg|gdpr|privacy (policy|notice)|terms (and|&) "
            r"conditions|subscribe|newsletter|marketing|talent (community|network|pool)"
            r"|receive .{0,30}(messages|e-?mails|texts|sms|whatsapp|updates)",
            Kind("consent", "extra.consent"),
        ),
        (r"sponsor|\bvisa\b|immigration|h-?1b", Kind("sponsorship", "needs_sponsorship")),
        (
            r"authori[sz]ed to work|authori[sz]ation to work|work authori[sz]ation|eligible to work"
            r"|right to work|legally (able|allowed|entitled|permitted) to work|work permit"
            r"|employment eligibility|legal(ly)? .{0,20}work in",
            Kind("work_authorization", "work_authorization"),
        ),
        (
            r"current (salary|compensation|ctc|pay)|present (salary|ctc)",
            Kind("current_salary", "extra.current_salary"),
        ),
        (
            r"salary|compensation|\bctc\b|\bpay\b (expect|require|range)|desired pay|expected pay"
            r"|remuneration|rate expectation",
            Kind("salary", "salary_expectation"),
        ),
        (r"criminal|convict|felony|misdemeanou?r|arrest", Kind("criminal", "extra.criminal_history")),
        (
            r"family member|relatives?\b|spouse|immediate family|business relationship"
            r"|conflicts? of interest|government (official|employee)|public official"
            r"|related to (an? )?(employee|director|officer)",
            Kind("relationship", "extra.relationship_disclosure"),
        ),
        (r"veteran|military|armed forces", Kind("veteran", "demographics.veteran_status")),
        (
            r"disabilit|disabled|handicap|chronic condition",
            Kind("disability", "demographics.disability_status"),
        ),
        (r"hispanic|latino|latinx", Kind("hispanic", "demographics.hispanic_latino")),
        (r"\brace\b|racial|ethnic", Kind("race", "demographics.race_ethnicity")),
        (r"transgender", Kind("transgender", "demographics.transgender")),
        (
            r"sexual orientation|lgbtq|\bgay\b|\blesbian\b|\bbisexual\b",
            Kind("orientation", "demographics.sexual_orientation"),
        ),
        (r"\bgender\b|\bsex\b", Kind("gender", "demographics.gender")),
        (r"pronoun", Kind("pronouns", "demographics.pronouns")),
        (r"citizen|nationality|national origin", Kind("citizenship", "extra.citizenship")),
        (r"security clearance|clearance level", Kind("clearance", "extra.security_clearance")),
        (
            r"\bus person\b|u\.s\. person|\bitar\b|export control|permanent resident|green card"
            r"|background (check|screening|investigation)|drug (test|screen)|visa status"
            r"|immigration status|work visa",
            Kind("legal_status", "extra.legal_status"),
        ),
        (r"date of birth|\bdob\b|\bage\b|birth ?date|\bold are you", Kind("age", "extra.age")),
        (r"religio|marital|pregnan|caste|\bsocial security\b|\bssn\b|\bpan (card|number)\b|aadhaar|passport",
         Kind("protected_class", "extra.protected_class")),
    )
]  # fmt: skip

# Not sensitive, but still answered from FixedAnswers first (the user wrote them).
_FIXED_ONLY: list[tuple[re.Pattern[str], Kind]] = [
    (re.compile(p, re.I), k)
    for p, k in (
        (
            r"notice period|when can you (start|join)|earliest (start|join)|start date|available to"
            r" (start|join)|availability to (start|join)|joining (time|date)|how soon",
            Kind("notice", "notice_period", sensitive=False),
        ),
        (
            r"relocat|willing to (move|work (on-?site|in office|from office))",
            Kind("relocation", "relocation", sensitive=False),
        ),
    )
]


def classify(label: str, api_sensitive: bool = False) -> tuple[bool, Kind | None]:
    """(sensitive?, the FixedAnswers kind that answers it, if a rule knows one).

    `api_sensitive` comes from the ATS (Greenhouse compliance section). It can make a field
    sensitive when no rule matches (then no key is known and the field stays blank and red); it
    can never make a rule-matched field less sensitive."""
    text = re.sub(r"\s+", " ", label).strip()
    for rx, kind in _RULES:
        if rx.search(text):
            return True, kind
    for rx, kind in _FIXED_ONLY:
        if rx.search(text):
            return api_sensitive, kind
    return api_sensitive, None


DECLINE = re.compile(
    r"decline|prefer not|do(n'?t| not) (wish|want)|choose not|not (to )?(say|disclose|answer)"
    r"|rather not|no answer",
    re.I,
)
