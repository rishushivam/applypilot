from applypilot.apply.brain import Brain
from applypilot.profile.schema import Bullet, Contact, Education, Experience, Profile


def profile() -> Profile:
    return Profile(
        contact=Contact(name="A B", email="a@b.c"),
        experiences=[
            Experience(id="old", company="Proactive", role="Intern", start="2024-03", end="2024-05"),
            Experience(
                id="now", company="ixigo", role="Software Engineer 2", start="2025-11",
                location="Gurugram, India", bullets=[Bullet(id="b1", text="Scaled bookings 16x")],
            ),
            Experience(id="mid", company="Policybazaar", role="SE 1", start="2024-06", end="2025-10"),
        ],
        education=[
            Education(
                id="mnnit", institution="MNNIT", degree="B.Tech", field="Electronics",
                start="2020", end="2024-06",
            )
        ],
    )  # fmt: skip


def ans(brain: Brain, label: str, section: str, pos: int = 0):  # type: ignore[no-untyped-def]
    return brain.answer(label, section, pos)


def test_blocks_resolve_to_the_right_job_most_recent_first() -> None:
    b = Brain(profile())
    assert ans(b, "Job Title *", "Work Experience 1").value == "Software Engineer 2"
    assert ans(b, "Company", "Work Experience 1").value == "ixigo"
    assert ans(b, "Company", "Work Experience 2").value == "Policybazaar"
    assert ans(b, "Company", "Work Experience 3").value == "Proactive"


def test_unnumbered_headings_use_their_order_on_the_page() -> None:
    b = Brain(profile())
    assert ans(b, "Company", "Work Experience", 1).value == "Policybazaar"


def test_dates_whole_and_split_month_year() -> None:
    b = Brain(profile())
    whole = ans(b, "From", "Work Experience 1")
    assert (whole.value, whole.kind) == ("2025-11", "date")
    month = ans(b, "From - Month", "Work Experience 1")
    year = ans(b, "From - Year", "Work Experience 1")
    assert (month.value, month.kind, year.value, year.kind) == (
        "11",
        "month_part",
        "2025",
        "year_part",
    )
    end = ans(b, "To - Month", "Work Experience 2")
    assert (end.value, end.kind) == ("10", "month_part")


def test_a_bare_month_is_never_guessed() -> None:
    assert ans(Brain(profile()), "Month *", "Work Experience 1") is None


def test_current_job_has_no_end_date_and_ticks_the_box() -> None:
    b = Brain(profile())
    to = ans(b, "To", "Work Experience 1")
    assert to.value == "" and to.na
    cur = ans(b, "I currently work here", "Work Experience 1")
    assert (cur.value, cur.kind) == ("true", "bool")
    assert ans(b, "I currently work here", "Work Experience 2").value == "false"


def test_role_description_comes_from_the_bullets_not_an_essay_model() -> None:
    assert (
        ans(Brain(profile()), "Role Description", "Work Experience 1").value
        == "Scaled bookings 16x"
    )


def test_a_block_with_no_entry_is_left_to_the_user() -> None:
    r = ans(Brain(profile()), "Company", "Work Experience 4")
    assert r.value == "" and r.na and r.confidence == 0 and "only 3" in r.note


def test_education_block() -> None:
    b = Brain(profile())
    assert ans(b, "School or University", "Education 1").value == "MNNIT"
    assert ans(b, "Field of Study", "Education").value == "Electronics"
    assert ans(b, "Degree", "Education").value == "B.Tech"
    assert ans(b, "To - Year", "Education").value == "2024"


def test_outside_a_known_section_the_mapper_decides() -> None:
    assert ans(Brain(profile()), "Company", "Personal Information") is None
    assert ans(Brain(profile()), "Company", "") is None


def test_dates_on_the_page_are_compared_by_year_and_month() -> None:
    from applypilot.apply.brain import same_value

    for page in ("11/2025", "2025-11", "November 2025", "Nov 2025"):
        assert same_value("date", "2025-11", page), page
    assert not same_value("date", "2025-11", "10/2025")
    assert same_value("month_part", "11", "November") and same_value("month_part", "11", "11")
    assert not same_value("month_part", "11", "Oct")
    assert same_value("year_part", "2025", "2025") and not same_value("year_part", "2025", "2024")
    assert same_value("bool", "true", "true") and not same_value("bool", "false", "true")
    assert same_value("text", "Software Engineer", " software  engineer ")


def test_relationship_and_conflict_questions_are_personal_not_essays() -> None:
    from applypilot.apply.sensitivity import classify

    for q in (
        "Do you or any of your relatives have direct or indirect interests in any business "
        "relationships in which Priceline.com LLC or any other Booking Holdings brand has?",
        "Is an immediate family member or equivalent currently employed by Deloitte in any capacity?",
    ):
        sensitive, kind = classify(q)
        assert sensitive and kind is not None and kind.key == "extra.relationship_disclosure"
