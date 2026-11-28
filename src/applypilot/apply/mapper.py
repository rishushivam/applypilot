"""Field mapping: decide the answer for every form field, in a fixed order.

  1. code rules over the profile and the resume file (name, email, links, current employer)
  2. FixedAnswers (notice period, relocation, and every sensitive question)
  3. field_memory (answers the user approved before; never sensitive, never essays)
  4. the decision tier: it picks a candidate key or one of the field's own options, never a value
  5. an essay draft for free-text questions, flagged yellow
  6. anything else stays blank and red

Sensitive fields (work authorization, sponsorship, demographics, disability, veteran, criminal
history, salary, ...) take only step 2; with no answer, or no option that matches it, they stay
blank and red. No model ever sees a contact detail or a fixed answer: the decision state holds
profile facts without contact data, and the fixed answers are matched to options in code.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date
from pathlib import Path

import structlog
from sqlalchemy.orm import Session

from applypilot.apply import memory
from applypilot.apply.essays import EssayDrafter
from applypilot.apply.models import Flag, PlannedField, Source
from applypilot.apply.sensitivity import DECLINE, Kind, classify
from applypilot.apply.yesno import yes_no
from applypilot.core.config import DecisionTask
from applypilot.discovery.base import FormField, FormOption, FormSchema, JobPosting
from applypilot.intake.integrity_gate import scan
from applypilot.llm.decision import (
    ChoiceQuestion,
    DecidedAnswer,
    DecisionClient,
    PrivacyViolation,
    Question,
)
from applypilot.profile.fixed_answers import FixedAnswers
from applypilot.profile.schema import Profile, slug
from applypilot.scoring.profile_summary import years_of_experience
from applypilot.tailor.facts import llm_visible_facts

ALT_TEXT = {"resume_text": "resume", "cover_letter_text": "cover_letter"}
NONE_OPTION = "none of these (the profile does not say)"
_YES_NO_QUESTION = re.compile(
    r"^\s*(are|do|does|did|have|has|will|would|can|could|is|were)\b", re.I
)
_YES = {"yes", "true", "y"}
_NO = {"no", "false", "n"}


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


_PLACE_ALIAS = {
    "gurgaon": "gurugram", "bangalore": "bengaluru", "bombay": "mumbai", "calcutta": "kolkata",
    "madras": "chennai", "ind": "india", "gbr": "uk", "usa": "usa",
}  # fmt: skip
_PLACE_SPELLINGS = {"gurugram": "gurgaon", "bengaluru": "bangalore", "mumbai": "bombay"}


def place_words(text: str) -> list[str]:
    """Words of a place name with a city's other spelling and a country code made the same (Gurgaon is
    Gurugram, IND is India), so an autocomplete's spelling can be compared with ours."""
    return [_PLACE_ALIAS.get(w, w) for w in norm(text).split()]


def other_spelling(city: str) -> str | None:
    return _PLACE_SPELLINGS.get(norm(city))


def match_option(value: str, options: list[FormOption]) -> FormOption | None:
    """The one option that means `value`, or None. Never guesses between several."""
    nv = norm(value)
    if not nv or not options:
        return None
    for o in options:  # exact, by label or by value
        if nv in (norm(o.label), norm(o.value)):
            return o
    if nv in _YES | _NO:  # "Yes" answers "Yes, I will require sponsorship" but not "No ..."
        want = "yes" if nv in _YES else "no"
        hits = [o for o in options if (norm(o.label).split() or [""])[0] == want]
        return hits[0] if len(hits) == 1 else None
    if DECLINE.search(value):
        hits = [o for o in options if DECLINE.search(o.label)]
        return hits[0] if len(hits) == 1 else None
    words = set(nv.split())
    hits = []
    for o in options:
        ow = set(norm(o.label).split())
        if ow and (words <= ow or ow <= words) and min(len(ow), len(words)) >= 1:
            hits.append(o)
    return hits[0] if len(hits) == 1 else None


def _looks_like_instruction(p: PlannedField) -> bool:
    """The question or one of its options holds an instruction aimed at an AI (integrity gate)."""
    return bool(scan("\n".join([p.label, *(o.label for o in p.options)])).flagged)


# Which profile values a text question may take, by what its label says. The model only chooses
# among the values whose pattern fits the label (first live run: it filled a LinkedIn question with
# the current employer, with confidence 0.95, when every candidate was offered for every question).
_CANDIDATE_LABELS: dict[str, re.Pattern[str]] = {
    k: re.compile(p, re.I)
    for k, p in {
        "years_experience": r"years?|experience|how long|how many",
        "current_company": r"company|employer|firm|organi[sz]ation|where do you work|current(ly)? (work|employ)",
        "current_title": r"title|role|position|designation|what do you do",
        "highest_degree": r"degree|education|qualification",
        "school": r"school|university|college|institution|alma mater",
        "graduation_year": r"graduat|passing year|year of (completion|passing)",
    }.items()
}


def candidates_for(label: str, candidates: dict[str, str]) -> dict[str, str]:
    return {
        k: v
        for k, v in candidates.items()
        if k in _CANDIDATE_LABELS and _CANDIDATE_LABELS[k].search(label)
    }


def _is_yes_no(options: list[FormOption]) -> bool:
    return match_option("Yes", options) is not None and match_option("No", options) is not None


def split_multi(value: str) -> list[str]:
    return [v.strip() for v in value.split(";") if v.strip()]


def split_name(full: str) -> tuple[str, str]:
    parts = full.split()
    if len(parts) <= 1:
        return full.strip(), ""
    return parts[0], " ".join(parts[1:])


def _latest_experience(profile: Profile) -> tuple[str, str] | None:
    if not profile.experiences:
        return None
    current = [e for e in profile.experiences if e.end is None]
    pool = current or profile.experiences
    e = max(pool, key=lambda x: x.start)
    return e.company, e.role


def _link(profile: Profile, *words: str, extra: Sequence[tuple[str, str]] = ()) -> str | None:
    """A link whose label or address names one of `words`: the profile's links first, then the ones
    in resume_extras.yaml. Links are filled by code and never sent to a model."""
    for label, url in [(lk.label, lk.url) for lk in profile.links] + list(extra):
        if any(w in slug(label) or w in url.lower() for w in words):
            return url
    return None


class Mapper:
    def __init__(
        self,
        profile: Profile,
        fixed: FixedAnswers,
        today: date,
        job: JobPosting,
        resume_path: Path | None = None,
        session: Session | None = None,
        decisions: DecisionClient | None = None,
        drafter: EssayDrafter | None = None,
        job_id: str | None = None,
        extra_links: Sequence[tuple[str, str]] = (),
    ) -> None:
        self._extra_links = list(extra_links)
        self._p = profile
        self._fixed = fixed
        self._today = today
        self._job = job
        self._resume = resume_path
        self._session = session
        self._decisions = decisions
        self._drafter = drafter
        self._job_id = job_id
        self.cost_usd = 0.0
        self.warnings: list[str] = []
        self._log = structlog.get_logger()

    def fits(self, label: str) -> bool:
        """Could a short value from the profile (years of experience, company, degree...) answer this?"""
        return bool(candidates_for(label, self._candidates()))

    # ---- step 1: code rules over the profile -------------------------------------------------

    def _profile_value(self, f: FormField) -> tuple[str, str] | None:
        """(value, key) from the profile, for the standard fields. Contact data stays in code."""
        first, last = split_name(self._p.contact.name)
        by_name = {
            "first_name": (first, "contact.name"),
            "last_name": (last, "contact.name"),
            "email": (self._p.contact.email, "contact.email"),
            "phone": (self._p.contact.phone or "", "contact.phone"),
        }
        if f.name in by_name:
            value, key = by_name[f.name]
            return (value, key) if value.strip() else None
        label = f.label.lower()
        rules: list[tuple[str, str | None, str]] = [
            (r"\bfirst name|given name|preferred (first )?name", first, "contact.name"),
            (r"\blast name|surname|family name", last, "contact.name"),
            (r"^\W*(full |legal )?name\W*$|your (full )?name", self._p.contact.name, "contact.name"),
            (r"e-?mail", self._p.contact.email, "contact.email"),
            (r"\bphone|mobile|contact number|telephone", self._p.contact.phone, "contact.phone"),
            (r"linkedin", _link(self._p, "linkedin", extra=self._extra_links), "link:linkedin"),
            (r"github", _link(self._p, "github", extra=self._extra_links), "link:github"),
            (r"portfolio|personal (web)?site|\bwebsite\b|\bblog\b", _link(self._p, "portfolio", "website", "personal", extra=self._extra_links), "link:portfolio"),
            (r"(current|present|previous|most recent|latest|last)( or (current|previous|present))? (company|employer|organi[sz]ation)", (_latest_experience(self._p) or ("", ""))[0], "exp:latest"),
            (r"(current|present|previous|most recent|latest|last)( or (current|previous|present))? (job )?(title|role|position)", (_latest_experience(self._p) or ("", ""))[1], "exp:latest"),
            (r"^\W*(current )?(location|city)\b|where are you (currently )?(based|located)|current location", self._p.contact.location, "contact.location"),
        ]  # fmt: skip
        for pattern, candidate, rule_key in rules:
            if candidate and candidate.strip() and re.search(pattern, label):
                return candidate.strip(), rule_key
        return None

    def _candidates(self) -> dict[str, str]:
        """Short profile values a text question may take, chosen by key (values filled by code)."""
        c: dict[str, str] = {"years_experience": str(years_of_experience(self._p, self._today))}
        if (latest := _latest_experience(self._p)) is not None:
            c["current_company"], c["current_title"] = latest
        if self._p.education:
            ed = self._p.education[0]
            c["highest_degree"] = f"{ed.degree}{', ' + ed.field if ed.field else ''}"
            c["school"] = ed.institution
            if ed.end:
                c["graduation_year"] = ed.end[:4]
        return c

    # ---- the whole form ----------------------------------------------------------------------

    def map(self, schema: FormSchema) -> list[PlannedField]:
        out: list[PlannedField] = []
        pending: list[PlannedField] = []
        names = {f.name for f in schema.fields}
        for f in schema.fields:
            if f.type == "hidden":
                continue
            if f.name in ALT_TEXT and ALT_TEXT[f.name] in names:
                continue  # the paste-text twin of a file upload: the file is the answer
            planned = self._first_pass(f)
            out.append(planned)
            if planned.source == "none" and not planned.sensitive:
                pending.append(planned)
        self._decide(pending)
        self._essays(pending)
        return out

    def _base(self, f: FormField, sensitive: bool) -> PlannedField:
        return PlannedField(
            name=f.name, label=f.label, type=f.type, required=f.required, section=f.section,
            sensitive=sensitive, options=f.options,
        )  # fmt: skip

    def _fill(
        self, p: PlannedField, value: str | None, source: Source, flag: Flag, key: str | None, note: str = ""
    ) -> PlannedField:  # fmt: skip
        p.value, p.source, p.flag, p.key, p.note = value, source, flag, key, note
        return p

    def _first_pass(self, f: FormField) -> PlannedField:
        sensitive, kind = classify(f.label, f.sensitive)
        p = self._base(f, sensitive)
        if f.type == "file":
            return self._file(f, p)
        if f.type == "unknown":
            p.note = "unsupported field type"
            return p
        if kind is not None and (sensitive or kind.sensitive is False):
            return self._from_fixed(f, p, kind, sensitive)
        if sensitive:  # the ATS flagged it (or a rule matched) but no key is known
            p.note = "sensitive question with no matching fixed-answer key; fill it yourself"
            return p
        if (pv := self._profile_value(f)) is not None:
            value, key = pv
            if f.type in ("single_select", "multi_select"):
                opt = match_option(value, f.options)
                if opt is not None:
                    return self._fill(p, opt.label, "profile", "green", key)
            elif f.type in ("text", "textarea"):
                return self._fill(p, value, "profile", "green", key)
        if self._session is not None and f.type not in ("textarea",):
            remembered = memory.lookup(self._session, p)
            if remembered is not None:
                if f.type == "single_select":
                    opt = match_option(remembered, f.options)
                    if opt is not None:
                        return self._fill(
                            p, opt.label, "field_memory", "green", None, "approved before"
                        )
                elif f.type == "multi_select":
                    picked = [match_option(v, f.options) for v in split_multi(remembered)]
                    if picked and all(picked):
                        labels = "; ".join(o.label for o in picked if o)
                        return self._fill(
                            p, labels, "field_memory", "green", None, "approved before"
                        )
                elif f.type == "text":
                    return self._fill(
                        p, remembered, "field_memory", "green", None, "approved before"
                    )
        return p

    def _file(self, f: FormField, p: PlannedField) -> PlannedField:
        text = f"{f.name} {f.label}".lower()
        if "cover" in text:
            p.note = "no cover letter is prepared"
        elif re.search(r"resume|cv\b|curriculum", text) and self._resume is not None:
            return self._fill(p, self._resume.name, "resume", "green", "resume.pdf")
        else:
            p.note = "file field with nothing to upload"
        return p

    def _from_fixed(
        self, f: FormField, p: PlannedField, kind: Kind, sensitive: bool
    ) -> PlannedField:
        key = kind.key
        if kind.name == "consent":  # ticking a consent box is the user's act, never ours
            p.note = "consent is never given for you: tick it yourself below"
            return p
        value = self._fixed.get(key)
        if f.type == "single_select" and _is_yes_no(f.options):
            derived = yes_no(kind.name, f.label, self._fixed, self._job.location)
            if derived is not None:  # structured answers decide, not the free-text wording
                opt = match_option(derived, f.options)
                if opt is not None:
                    return self._fill(p, opt.label, "fixed_answers", "green", key)
        if value is None:
            p.note = f"fixed answer {key!r} is not set"
            return p
        if f.type == "single_select":
            opt = match_option(value, f.options)
            if opt is None:
                p.note = f"your fixed answer {key!r} matches none of the options; choose by hand"
                return p
            return self._fill(p, opt.label, "fixed_answers", "green", key)
        if f.type in ("text", "textarea"):
            return self._fill(p, value, "fixed_answers", "green", key)
        if (
            f.type == "multi_select"
        ):  # "Asian" ticks the one option named Asian; every part must match
            picked = [match_option(part, f.options) for part in split_multi(str(value))]
            if picked and all(picked):
                labels = "; ".join(o.label for o in picked if o)
                return self._fill(p, labels, "fixed_answers", "green", key)
            p.note = f"your fixed answer {key!r} matches none of the options; choose by hand"
            return p
        p.note = "this field type cannot be filled from a fixed answer"
        return p

    # ---- step 4: the decision tier ------------------------------------------------------------

    def _decide(self, pending: list[PlannedField]) -> None:
        if self._decisions is None:
            for p in pending:
                if p.type in ("single_select", "text"):
                    p.note = "no decision client: left blank"
            return
        cands = self._candidates()
        qs: list[Question] = []
        by_id: dict[str, PlannedField] = {}
        for i, p in enumerate(pending):
            qid = f"q{i}"
            if _looks_like_instruction(p):  # form text is untrusted: never put it in a prompt
                p.note = "the question text looks like an instruction; not sent to a model"
                self.warnings.append(f"not sent to a model (instruction-like text): {p.name}")
                continue
            if p.type == "single_select" and p.options:
                labels = list(dict.fromkeys(o.label for o in p.options))
                options = [*labels, NONE_OPTION][:255]
                qs.append(ChoiceQuestion(id=qid, prompt=p.label, options=options))
            elif p.type == "text":
                fits = candidates_for(p.label, cands)
                if not fits:  # nothing in the profile could answer this question: do not ask
                    p.note = "no profile value fits this question"
                    continue
                qs.append(
                    ChoiceQuestion(
                        id=qid, prompt=p.label, options=[*fits, NONE_OPTION],
                        descriptions=dict(fits),
                    )
                )  # fmt: skip
            else:
                continue
            by_id[qid] = p
        if not qs:
            return
        facts = {
            k: v
            for k, v in llm_visible_facts(self._p, self._today).items()
            if not (k.startswith(("exp:", "proj:")) and k.count(":") >= 2)  # headlines, no bullets
        }
        state = {  # stable first, public job text last
            "candidate": facts,
            "task": (
                "Pick the answer to each form question that the candidate facts support. If the "
                f"facts do not say, pick '{NONE_OPTION}'."
            ),
            "job": {"company": scan(self._job.company).text, "title": scan(self._job.title).text},
        }
        try:
            res = self._decisions.decide(DecisionTask.FIELD_MAP, state, qs, job_id=self._job_id)
        except PrivacyViolation:
            # a question or option holds a value that must stay local: ask nothing, leave blank
            for p in by_id.values():
                p.note = "not asked: the question holds a protected value; fill it yourself"
            self.warnings.append("some questions were not sent to a model (protected value)")
            return
        self.cost_usd += res.cost_usd
        for ans in res.answers:
            self._apply_answer(by_id[ans.id], ans, cands)

    def _apply_answer(self, p: PlannedField, ans: DecidedAnswer, cands: dict[str, str]) -> None:
        pick = str(ans.value)
        if pick == NONE_OPTION:
            p.note = "the profile does not say"
            return
        flag: Flag = ans.flag
        if flag == "red":
            p.note = f"low confidence ({ans.confidence:.2f}): left blank"
            return
        if p.type == "single_select":
            opt = next((o for o in p.options if o.label == pick), None)
            if opt is None:  # the client validates this too; code never trusts an answer
                p.note = "the answer is not one of the options"
                return
            value, key = opt.label, opt.value
            if _YES_NO_QUESTION.match(p.label) and flag == "green":
                flag = "yellow"  # an unverified claim about the candidate is never green
        else:
            if pick not in candidates_for(p.label, cands):  # code re-checks what it offered
                p.note = "the answer is not a profile value that fits this question"
                return
            value, key = cands[pick], pick
        self._fill(p, value, "mapper", flag, key, f"confidence {ans.confidence:.2f}")

    # ---- step 5: essays -----------------------------------------------------------------------

    def _essays(self, pending: list[PlannedField]) -> None:
        for p in pending:
            if p.source != "none" or p.type != "textarea":
                continue
            if self._drafter is None:
                p.note = "essay question: no drafter, write it yourself"
                continue
            if _looks_like_instruction(p):
                p.note = "the question text looks like an instruction; write it yourself"
                self.warnings.append(f"no essay drafted (instruction-like text): {p.name}")
                continue
            try:
                res = self._drafter.draft(p.label, self._p, self._job, self._today, self._job_id)
            except PrivacyViolation:  # one essay never fails the whole form
                p.note = "not asked: the request holds a protected value; write it yourself"
                self.warnings.append(f"no essay drafted (protected value in the request): {p.name}")
                continue
            self.cost_usd += res.cost_usd
            if res.text:
                self._fill(
                    p, res.text, "essay_draft", "yellow", None, "draft: edit before approving"
                )
            else:
                p.note = f"draft rejected by the checks ({res.reason}); write it yourself"
