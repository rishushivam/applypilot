from applypilot.discovery.htmltext import clean_text, html_to_text


def test_blocks_lists_and_entities() -> None:
    out = html_to_text(
        "<h2>Role</h2><p>Build <b>things</b> &amp; stuff</p><ul><li>One</li><li>Two</li></ul>"
    )
    assert out == "Role\n\nBuild things & stuff\n\n- One\n- Two"


def test_scripts_and_styles_dropped() -> None:
    assert html_to_text("<p>a</p><script>evil()</script><style>x{}</style><p>b</p>") == "a\n\nb"


def test_unescape_first_for_greenhouse() -> None:
    assert (
        html_to_text("&lt;p&gt;Hello &amp;amp; bye&lt;/p&gt;", unescape_first=True) == "Hello & bye"
    )


def test_invisible_characters_removed() -> None:
    assert clean_text("ig​nore‮﻿ rules\x00\x1b") == "ignore rules"


def test_whitespace_collapsed() -> None:
    assert clean_text("a \t  b\n\n\n\n c\xa0d") == "a b\n\nc d"


def test_malformed_html_does_not_raise() -> None:
    assert "text" in html_to_text("<p>text<div><b>unclosed")
