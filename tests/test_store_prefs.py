from __future__ import annotations

from pathlib import Path

import pytest

from metomail import prefs
from metomail.store import Store


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "db.sqlite")


def test_database_is_private(tmp_path: Path, store: Store) -> None:
    assert (store.path.stat().st_mode & 0o777) == 0o600


def test_meta_round_trip(store: Store) -> None:
    assert store.get_meta("x") is None
    store.set_meta("x", "1")
    store.set_meta("x", "2")
    assert store.get_meta("x") == "2"
    store.set_json("j", {"a": [1, 2]})
    assert store.get_json("j", None) == {"a": [1, 2]}


def test_pending_ops_queue(store: Store) -> None:
    a = store.enqueue_op("acct", "move", {"ids": ["x"]})
    store.enqueue_op("acct", "remove", {"ids": ["y"]})
    store.enqueue_op("other", "move", {"ids": ["z"]})
    ops = store.pending_ops("acct")
    assert [o["op"] for o in ops] == ["move", "remove"]
    store.fail_op(a, "boom")
    assert store.pending_ops("acct")[0]["attempts"] == 1
    store.finish_op(a)
    assert store.count_pending_ops("acct") == 1


def test_preferences_are_validated(store: Store) -> None:
    assert prefs.get_preferences(store)["conversation_view"] is True
    assert (
        prefs.set_preferences(store, {"conversation_view": False, "unknown": 1})[
            "conversation_view"
        ]
        is False
    )
    with pytest.raises(ValueError):
        prefs.set_preferences(store, {"conversation_view": "yes"})
    with pytest.raises(ValueError):
        prefs.set_preferences(store, {"page_size": 5})
    with pytest.raises(ValueError):
        prefs.set_preferences(store, {"auto_translate": [{"from": "x;y", "to": "en"}]})
    out = prefs.set_preferences(store, {"auto_translate": [{"from": "nl", "to": "en", "x": 1}]})
    assert out["auto_translate"] == [{"from": "nl", "to": "en"}]


def test_image_policy(store: Store) -> None:
    prefs.update_image_policy(
        store, add_domains=["Example.COM"], add_senders=["a@b.org"], groups={"developer": True}
    )
    allowed = prefs.allowed(store)
    assert "example.com" in allowed["domains"]
    assert "github.com" in allowed["domains"]
    assert allowed["senders"] == ["a@b.org"]
    prefs.update_image_policy(store, remove_domains=["example.com"], groups={"developer": False})
    assert prefs.allowed(store)["domains"] == []
    for bad in (["not a domain"], ["javascript:alert(1)"]):
        with pytest.raises(ValueError):
            prefs.update_image_policy(store, add_domains=bad)
    with pytest.raises(ValueError):
        prefs.update_image_policy(store, groups={"nope": True})


def test_a_refused_image_entry_is_named_plainly(store: Store) -> None:
    # Shown as typed in Settings, not as a Python repr ("Not a domain: 'exa_mple'").
    with pytest.raises(ValueError, match=r"^Not a domain name: exa_mple$"):
        prefs.update_image_policy(store, add_domains=["exa_mple"])
    with pytest.raises(ValueError, match=r"^Not an email address: a@b$"):
        prefs.update_image_policy(store, add_senders=["a@b"])
