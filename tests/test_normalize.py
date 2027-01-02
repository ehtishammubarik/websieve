from websieve.clean.normalize import (
    collapse_whitespace,
    normalize,
    normalize_unicode,
    strip_invisible,
)


def test_strips_zero_width_and_bidi():
    assert strip_invisible("a​b‮c") == "abc"


def test_strips_control_chars_but_keeps_newline_and_tab():
    assert strip_invisible("a\x00b\x07c\nd\te") == "abc\nd\te"


def test_nfkc_folds_compatibility_forms():
    # Fullwidth Latin and the 'fi' ligature both fold under NFKC.
    assert normalize_unicode("Ｈｅｌｌｏ") == "Hello"
    assert normalize_unicode("ﬁle") == "file"


def test_preserves_paragraph_breaks_but_collapses_excess():
    assert collapse_whitespace("a\n\n\n\n\nb") == "a\n\nb"


def test_collapses_horizontal_runs_without_eating_newlines():
    assert collapse_whitespace("a   \t  b\nc") == "a b\nc"


def test_folds_typographic_quotes():
    assert normalize("“quoted” and ’s") == '"quoted" and \'s'


def test_empty_input_is_safe():
    assert normalize("") == ""
    assert normalize("   \n\n  ") == ""


def test_is_idempotent():
    raw = "  “Hello”​   \n\n\n world Ａ  "
    once = normalize(raw)
    assert normalize(once) == once


def test_preserves_indentation_inside_backtick_fences():
    src = "```python\ndef hello():\n    print('hi')\n    if x:\n        y()\n```"
    assert normalize(src) == src


def test_preserves_multiple_fences_and_surrounding_lists():
    src = (
        "  - First item\n"
        "  - Second item\n"
        "\n"
        "```python\n"
        "def hello():\n"
        "    return 1\n"
        "```\n"
        "\n"
        "  - Third item\n"
        "\n"
        "~~~~yaml\n"
        "services:\n"
        "  web:\n"
        "    image: 'nginx'\n"
        "~~~~\n"
        "\n"
        "  “Closing” prose   with  spaces"
    )
    expected = (
        "- First item\n"
        "- Second item\n"
        "```python\n"
        "def hello():\n"
        "    return 1\n"
        "```\n"
        "- Third item\n"
        "~~~~yaml\n"
        "services:\n"
        "  web:\n"
        "    image: 'nginx'\n"
        "~~~~\n"
        '"Closing" prose with spaces'
    )
    assert normalize(src) == expected


def test_longer_fences_and_different_markers_do_not_close_each_other():
    src = "````markdown\n~~~python\n    indented()\n~~~\n````\nNormal   prose"
    assert normalize(src) == "````markdown\n~~~python\n    indented()\n~~~\n````\nNormal prose"


def test_unterminated_fence_does_not_protect_rest_of_document():
    src = "```python\n    def hello():\n        pass\n\n  More   prose"
    assert normalize(src) == "```python\ndef hello():\npass\n\nMore prose"


def test_normalized_text_with_fences_is_idempotent():
    raw = "  “Intro”   \n\n````python\n    def f():\n        return 'x'\n````\n\n Trailing   text  "
    once = normalize(raw)
    assert normalize(once) == once
