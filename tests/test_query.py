from datetime import datetime

import pytest

from metomail.query import MAX_QUERY_LENGTH, parse_size, relative_date, translate_query


def q(text: str, me: list[str] | None = None) -> str:
    return translate_query(text, me=me).query


@pytest.mark.parametrize(
    ("gmail", "notmuch"),
    [
        ("", "*"),
        ("*", "*"),
        ("hello world", "hello world"),
        ("from:alice", "from:alice"),
        ("from:alice@example.com", "from:alice@example.com"),
        ("to:bob subject:meeting", "to:bob subject:meeting"),
        ("cc:carol", "Cc:carol"),
        ("bcc:dave", "Bcc:dave"),
        ("list:dev.lists.example", "List:dev.lists.example"),
        ("deliveredto:me@example.com", "DeliveredTo:me@example.com"),
        ("rfc822msgid:<abc@x>", "id:abc@x"),
        ("filename:report.pdf", "attachment:report.pdf"),
        ("is:unread", "tag:unread"),
        ("is:read", "NOT tag:unread"),
        ("is:starred", "tag:flagged"),
        ("in:inbox", "tag:inbox"),
        ("in:trash", "tag:deleted"),
        ("in:spam", "tag:spam"),
        ("in:sent", "tag:sent"),
        ("label:work", "tag:work"),
        ('label:"Cloud Providers"', 'tag:"Cloud Providers"'),
        ("label:^u", "tag:unread"),
        ("has:attachment", "tag:attachment"),
        ("has:yellow-star", "tag:flagged"),
        ("after:2024/01/05", "date:2024-01-05.."),
        ("before:2024/12/31", "date:..2024-12-31"),
        ("-from:alice", "NOT from:alice"),
        ("-meeting", "NOT meeting"),
        ("from:a OR from:b", "from:a OR from:b"),
        ("{from:a from:b}", "(from:a OR from:b)"),
        ("-{a b}", "NOT (a OR b)"),
        ("(a b) c", "(a b) c"),
        ("+exact", '"exact"'),
    ],
)
def test_translation(gmail: str, notmuch: str) -> None:
    assert q(gmail) == notmuch


@pytest.mark.parametrize(
    "phrase",
    ['"is:unread"', 'subject:"this is:unread now"', '"has:attachment from:x"'],
)
def test_operators_inside_quotes_are_untouched(phrase: str) -> None:
    out = q(phrase)
    assert "tag:" not in out
    assert "is:unread" in out or "has:attachment" in out


def test_operator_is_only_recognised_as_a_whole_token() -> None:
    # "is:ready" is a label named "ready", not "is:read" followed by "y".
    assert q("is:ready") == "tag:ready"
    assert q("this:readme") == '"this:readme"'


def test_quotes_inside_values_are_escaped() -> None:
    assert q('label:"a""b"') == 'tag:"a""b"'
    assert q('subject:"say ""hi"""') == 'subject:"say ""hi"""'


def test_from_me_uses_account_addresses() -> None:
    assert q("from:me", me=["me@example.com"]) == "from:me@example.com"
    assert q("to:me", me=["a@x.org", "b@y.org"]) == "(to:a@x.org OR to:b@y.org)"


def test_from_me_without_identity_is_reported_not_guessed() -> None:
    out = translate_query("from:me")
    assert out.query == "*"
    assert out.ignored == ["from:me"]


def test_spam_and_trash_are_excluded_unless_asked_for() -> None:
    assert translate_query("hello").include_excluded is False
    assert translate_query("in:anywhere hello").include_excluded is True


def test_size_operators_become_filters() -> None:
    out = translate_query("from:alice larger:1M")
    assert out.query == "from:alice"
    assert out.min_size == 1024 * 1024
    assert translate_query("smaller:2K").max_size == 2048
    # Gmail's size: means larger-than
    assert translate_query("size:1M").min_size == translate_query("larger:1M").min_size


def test_size_only_query_matches_everything() -> None:
    out = translate_query("larger:5M")
    assert out.query == "*"
    assert out.size_filtered


def test_unsupported_operators_are_dropped_and_reported() -> None:
    out = translate_query("has:drive category:social report")
    assert out.query == "report"
    assert out.ignored == ["has:drive", "category:social"]


def test_dangling_boolean_operators_are_removed() -> None:
    assert q("a OR") == "a"
    assert q("OR a") == "a"
    assert q("a AND AND b") == "a AND b"


def test_unbalanced_groups_do_not_break_the_query() -> None:
    assert q("(a b") == "(a b)"
    assert q("a b)") == "a b"
    assert q('subject:"unterminated') == 'subject:"unterminated"'


def test_query_length_is_bounded() -> None:
    with pytest.raises(ValueError):
        translate_query("x" * (MAX_QUERY_LENGTH + 1))


def test_relative_dates() -> None:
    now = datetime(2026, 3, 31, 12, 0)
    assert relative_date("7d", now) == "2026-03-24"
    assert relative_date("1m", now) == "2026-02-28"  # clamps to month length
    assert relative_date("1y", datetime(2028, 2, 29)) == "2027-02-28"
    assert relative_date("bogus", now) is None


def test_relative_date_operators() -> None:
    assert q("newer_than:7d").startswith("date:")
    assert q("newer_than:7d").endswith("..")
    assert q("older_than:1y").startswith("date:..")


@pytest.mark.parametrize(
    ("spec", "size"),
    [("500", 500), ("5K", 5120), ("2M", 2 * 1024**2), ("1G", 1024**3), ("3mb", 3 * 1024**2)],
)
def test_parse_size(spec: str, size: int) -> None:
    assert parse_size(spec) == size


def test_parse_size_rejects_garbage() -> None:
    assert parse_size("big") is None
