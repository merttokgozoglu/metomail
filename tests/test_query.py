import shutil
from datetime import datetime
from pathlib import Path

import pytest

from metomail.notmuch import Notmuch
from metomail.query import MAX_QUERY_LENGTH, parse_size, relative_date, translate_query


def q(text: str, me: list[str] | None = None) -> str:
    return translate_query(text, me=me).query


@pytest.mark.parametrize(
    ("gmail", "notmuch"),
    [
        ("", "*"),
        ("*", "*"),
        ("hello world", "hello AND world"),
        ("from:alice", "from:alice"),
        ("from:alice@example.com", "from:alice@example.com"),
        ("to:bob subject:meeting", "to:bob AND subject:meeting"),
        ("cc:carol", "Cc:carol"),
        ("bcc:dave", "Bcc:dave"),
        ("list:dev.lists.example", "List:dev.lists.example"),
        ("deliveredto:me@example.com", "DeliveredTo:me@example.com"),
        ("rfc822msgid:<abc@x>", "id:abc@x"),
        ("filename:report.pdf", "attachment:report.pdf"),
        ("is:unread", "tag:unread"),
        ("is:read", "(NOT tag:unread)"),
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
        ("-from:alice", "(NOT from:alice)"),
        ("-meeting", "(NOT meeting)"),
        ("-meeting lunch", "(NOT meeting) AND lunch"),
        ("NOT meeting lunch", "(NOT meeting) AND lunch"),
        ("lunch AND not (a b)", "lunch AND (NOT (a AND b))"),
        ("NOT -meeting", "meeting"),
        ("-is:read", "(NOT (NOT tag:unread))"),
        ("lunch -not", 'lunch AND (NOT "not")'),
        ("lunch NOT", "lunch"),
        ("(lunch NOT) a", "(lunch) AND a"),
        ("lunch NOT OR a", "lunch OR a"),
        ("from:a OR from:b", "from:a OR from:b"),
        ("{from:a from:b}", "(from:a OR from:b)"),
        ("-{a b}", "(NOT (a OR b))"),
        ("-(a b", "(NOT (a AND b))"),
        ("(a b) c", "(a AND b) AND c"),
        ("+exact", '"exact"'),
        # The field is for each word of the group, and what is before it for the group.
        ("from:(alice bob)", "(from:alice AND from:bob)"),
        ("hello NOT from:(alice OR bob)", "hello AND (NOT (from:alice OR from:bob))"),
        ("-from:{alice bob} x", "(NOT (from:alice OR from:bob)) AND x"),
        ("subject:(a (b OR c) -d)", "(subject:a AND (subject:b OR subject:c) AND (NOT subject:d))"),
        ("subject:(a) b", "(subject:a) AND b"),
        ("(subject:(a) b)", "((subject:a) AND b)"),
        ('subject:("a b" +c from:d)', '(subject:"a b" AND subject:"c" AND from:d)'),
        ("-is:(unread starred)", "(NOT (tag:unread AND tag:flagged))"),
        ("from:() a", "a"),
        ("from:(a", "(from:a)"),
        ("foo:(a b)", '"foo:" AND (a AND b)'),
        ("-from: alice", "(NOT alice)"),
        ("NOT from: alice", "(NOT alice)"),
        # Signs are no words.
        ("Europe -> Asia", "Europe AND Asia"),
        ("common (€)", "common"),
        ('a "€" -"->" --- -… _ :-) b', "a AND b"),
        ("subject:€ common", "common"),
        ("-subject:(-> a)", "(NOT (subject:a))"),
        ("a OR €", "a"),
        ("label:€", 'tag:"€"'),
        # Words that are operators elsewhere.
        ('hello NOT "or"', 'hello AND (NOT "or")'),
        ('hello NOT ")"', "hello"),
        ("not* a", "body:not* AND a"),
        ("to:or* body:not* subject:or*", 'to:or* AND body:not* AND subject:"or*"'),
        # Two dots are a range.
        ("order ready...", "order AND ready"),
        ('...a b..c -d..e "f..." ..', 'a AND "b c" AND (NOT "d e") AND "f"'),
        ("subject:ready... to:a..b or...", 'subject:ready AND to:"a b" AND "or"'),
        ("date:2024-01-01..2024-02-01", "date:2024-01-01..2024-02-01"),
        # Of a command, and no minus.
        ("docker run --rm -it", "docker AND run AND rm AND (NOT it)"),
        ("a -- --- b", "a AND b"),
        # Other languages' quotes, and one that is none.
        ("\u201enear miss\u201c x", '"near miss" AND x'),
        ("subject:\u201enear miss\u201d x", 'subject:"near miss" AND x'),
        ('\u201enear miss" x', '"near miss" AND x'),
        ("12\u201d from:x", "12 AND from:x"),
        ("subject:not", 'subject:"not"'),
    ],
)
def test_translation(gmail: str, notmuch: str) -> None:
    assert q(gmail) == notmuch


@pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")
def test_a_minus_is_for_the_term_it_stands_before(tmp_path: Path) -> None:
    """A search for read mail from before 2024 found nearly all mail: all that
    is not both unread and that old."""
    nm = Notmuch(tmp_path / "config", tmp_path / "mail")
    nm.config_path.write_text(
        f"[database]\npath={tmp_path / 'mail'}\n[new]\ntags=\n[maildir]\nsynchronize_flags=true\n"
    )
    for folder in ("cur", "new", "tmp"):
        (tmp_path / "mail" / "a" / folder).mkdir(parents=True)
    for name, text, flags, year in (
        ("old", "lunch", "S", 2020),
        ("unread", "lunch", "", 2027),
        ("dinner", "dinner", "S", 2027),
        ("both", "dinner and lunch", "S", 2027),
        ("none", "nothing", "", 2020),
    ):
        (tmp_path / "mail" / "a" / "cur" / f"{name}:2,{flags}").write_text(
            f"Message-ID: <{name}@x>\nFrom: {name}@x\nSubject: s\n"
            f"Date: Wed, 1 Jan {year} 10:00:00 +0000\n\n{text}\n"
        )
    nm.new()
    for query, found in (
        ("is:read lunch", "both old"),
        ("is:read before:2024/01/01", "old"),
        ("is:read", "both dinner old"),
        ("-is:read", "none unread"),
        ("-dinner lunch", "old unread"),
        ("NOT dinner lunch", "old unread"),
        ("lunch -dinner", "old unread"),
        ("-lunch -dinner", "none"),
        ("-(lunch dinner) is:read", "dinner old"),
        ("-{lunch dinner} after:2019/01/01", "none"),
        ("-from:old is:unread", "none unread"),
        ("dinner OR -is:read", "both dinner none unread"),
        ("from:(old OR dinner)", "dinner old"),
        ("lunch NOT from:(old OR both)", "unread"),
        ("-from:(old OR both) lunch", "unread"),
        ("lunch -> €", "both old unread"),
        ("(lunch OR dinner) (€) -> is:read", "both dinner old"),
        ("noth* -subject:€", "none"),
        ("not* OR or*", "none"),
        # notmuch takes two terms of one field for either of them.
        ("is:unread in:spam", ""),
        ("after:2021/01/01 before:2027/06/01 -lunch", "dinner"),
        ("after:2019/01/01 before:2021/01/01", "none old"),
        ("newer_than:90y older_than:80y", ""),
        ("from:(old x)", "old"),
        ("subject:(s zebra)", ""),
        ("subject:s subject:zebra", ""),
        ("lunch NEAR dinner", "both"),
        ("dinner... AND lunch", "both"),
        ("lunch --dinner", "both"),
        ("subject:or", ""),
        ('lunch NOT "and"', "old unread"),
    ):
        ids = nm.search_messages(q(query), 0, 10)
        assert sorted(i.partition("@")[0] for i in ids) == found.split(), query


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
    assert q("(a b") == "(a AND b)"
    assert q("a b)") == "a AND b"
    assert q('subject:"unterminated') == 'subject:"unterminated"'


def test_a_search_without_a_word_says_so() -> None:
    """It lists everything, as one for an operator that is not supported."""
    assert (translate_query("€").query, translate_query("€").ignored) == ("*", ["€"])
    assert translate_query("a €").ignored == []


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
