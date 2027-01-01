from __future__ import annotations

import imaplib
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from metomail import gmail, mbsync, sync
from metomail.accounts import Account, Accounts, Server
from metomail.service import AccountService
from metomail.settings import Settings
from metomail.store import Store

pytestmark = pytest.mark.skipif(not shutil.which("notmuch"), reason="needs notmuch")


@pytest.fixture
def worker(tmp_path: Path) -> sync.AccountWorker:
    settings = Settings(data_dir=tmp_path / "data")
    settings.ensure_dirs()
    store = Store(settings.db_path)
    accounts = Accounts(store, settings)
    acct = accounts.save(
        Account(
            id="a",
            email="a@example.com",
            imap=Server("imap.example.com", 993, "ssl", "a"),
            roles={"inbox": "INBOX"},
            prefix="",
        ),
        imap_password="pw",
    )
    return sync.AccountWorker(AccountService(acct, accounts, store), interval=0)


def test_queued_server_changes_run_before_mbsync(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    order: list[str] = []
    monkeypatch.setattr(sync, "run_pending", lambda *a, **kw: order.append("pending") or (0, 0))

    def fake_run(config, group, on_event, timeout=0, ops=(), on_start=None):
        order.append("mbsync")
        return 0

    monkeypatch.setattr(mbsync, "run", fake_run)
    worker.sync()
    assert order[:2] == ["pending", "mbsync"]
    assert worker.status.state == "idle"


def test_mail_is_indexed_while_mbsync_is_still_downloading(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    # isync prints its "Near: +N" counter only to a terminal; through a pipe it
    # comes once, in the summary at the very end. A first download of a large
    # mailbox runs for hours, and the inbox must fill in as it goes (live,
    # 2026-12-21: 27,000 messages on disk, none in the index, after 90 minutes).
    monkeypatch.setattr(worker, "INDEX_EVERY", 0.05)
    nm = worker.svc.nm
    seen: list[tuple[int, int]] = []

    def fake_run(config, group, on_event, timeout=0, ops=(), on_start=None):
        if seen:  # the second pass finds nothing new
            on_event(mbsync.parse_line("Channels: 1    Boxes: 1    Far: +0 *0 #0 -0    Near: +0"))
            return 0
        cur = nm.mail_dir / "INBOX" / "cur"
        cur.mkdir(parents=True, exist_ok=True)
        for d in ("new", "tmp"):
            (cur.parent / d).mkdir(exist_ok=True)
        (cur / "1.x:2,S").write_bytes(
            b"From: s@example.test\nSubject: hi\nMessage-ID: <early@example.test>\n\nbody\n"
        )
        on_event(mbsync.parse_line("Synchronizing..."))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not nm.count("tag:inbox"):
            time.sleep(0.02)
        seen.append((nm.count("tag:inbox"), worker.status.pulled))
        on_event(mbsync.parse_line("Channels: 1    Boxes: 1    Far: +0 *0 #0 -0    Near: +1"))
        return 0

    monkeypatch.setattr(mbsync, "run", fake_run)
    worker.sync()
    assert seen[0] == (1, 1)  # in the inbox, and counted, before mbsync finished
    assert worker.status.state == "idle"
    assert worker.status.pulled == 1


def test_auth_failure_is_named(monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker) -> None:
    def fake_run(config, group, on_event, timeout=0, ops=(), on_start=None):
        on_event(
            mbsync.parse_line("IMAP command 'LOGIN' returned an error: NO [AUTHENTICATIONFAILED]")
        )
        return 1

    monkeypatch.setattr(mbsync, "run", fake_run)
    worker.sync()
    assert worker.status.error_kind == "auth"


@pytest.mark.skipif(not shutil.which("mbsync"), reason="needs mbsync")
def test_a_config_that_mbsync_may_not_read_is_named(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker, tmp_path: Path
) -> None:
    """Ubuntu's AppArmor profile for /usr/bin/mbsync keeps the config file from
    it, and mbsync exits with 1, as after a partial sync: "Some messages could
    not be synced; will retry", while no mail ever came (measured with Ubuntu
    26.04 and 1.7.0 in rootless Podman, 2027-01-01). Here the file's mode does
    it, to the real mbsync: what counts is how that one says it."""
    write = mbsync.write_config

    def unreadable(*args, **kwargs) -> Path:
        path = write(*args, **kwargs)
        path.chmod(0)
        return path

    monkeypatch.setattr(mbsync, "write_config", unreadable)
    if os.geteuid() == 0:  # who may read any file: mbsync runs as somebody else
        as_nobody = tmp_path / "bin" / "mbsync"
        as_nobody.parent.mkdir()
        as_nobody.write_text(
            f'#!/bin/sh\nexec setpriv --reuid 65534 {shutil.which("mbsync")} "$@"\n'
        )
        as_nobody.chmod(0o755)
        monkeypatch.setenv("PATH", f"{as_nobody.parent}:{os.environ['PATH']}")
    worker.sync()
    status = worker.status
    assert (status.state, status.error_kind) == ("error", "local"), status
    assert "not allowed to read its config file" in status.error
    heading = "mbsync may not read its config file"
    assert f'"{heading}" in docs/deployment.md' in status.error
    guide = Path(__file__).parent.parent / "docs" / "deployment.md"
    assert f"\n## {heading}\n" in guide.read_text(encoding="utf-8")


@pytest.mark.skipif(not shutil.which("mbsync"), reason="needs mbsync")
def test_a_config_that_mbsync_cannot_open_is_no_partial_sync(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker, tmp_path: Path
) -> None:
    monkeypatch.setattr(mbsync, "write_config", lambda *args, **kwargs: tmp_path / "gone")
    worker.sync()
    status = worker.status
    assert (status.state, status.error_kind) == ("error", "local"), status
    assert "mbsync cannot open its config file (No such file or directory)" in status.error


def test_unexpected_errors_do_not_leave_the_status_syncing(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    def boom(*a, **kw):
        raise ValueError("odd folder name")

    monkeypatch.setattr(mbsync, "run", boom)
    worker.sync()
    assert worker.status.state == "error"
    assert "odd folder name" in worker.status.error


def test_stop_kills_a_running_mbsync(worker: sync.AccountWorker) -> None:
    proc = subprocess.Popen(["sleep", "30"])
    worker._proc = proc
    assert worker.stop(timeout=5)
    assert proc.poll() is not None


def test_an_mbsync_that_starts_as_the_worker_is_told_to_stop_ends_too(
    worker: sync.AccountWorker,
) -> None:
    worker.end()  # which finds no mbsync yet
    proc = subprocess.Popen(["sleep", "30"])
    worker._track(proc)
    assert proc.wait(timeout=5) == -signal.SIGTERM


def test_no_worker_starts_once_the_server_stops(worker: sync.AccountWorker) -> None:
    engine = sync.SyncEngine(interval=0)
    engine.end()
    late = engine.ensure(worker.svc)  # a request that is still running adds an account
    assert late._thread is None


@pytest.mark.parametrize("error", [ValueError("odd"), imaplib.IMAP4.error("BAD"), TimeoutError()])
def test_labels_that_cannot_be_read_do_not_end_a_sync(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker, error: Exception
) -> None:
    def fail(self: gmail.LabelSync) -> None:
        raise error

    monkeypatch.setattr(gmail.LabelSync, "run", fail)
    worker._gmail_labels()


def test_an_outage_does_not_use_up_attempts(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    from metomail import actions
    from metomail.imap import ImapError

    store = worker.svc.store
    store.enqueue_op("a", "move", {"ids": ["m@x"], "sources": ["INBOX"], "dest": "Archive"})

    def offline(*a, **kw):
        raise ImapError("Cannot connect", "network")

    monkeypatch.setattr(actions, "WriteClient", offline)
    for _ in range(actions.MAX_ATTEMPTS + 2):
        assert actions.run_pending(worker.svc) == (0, 0)
    [op] = store.pending_ops("a")
    assert op["attempts"] == 0


def _settled(config, group, on_event, timeout=0, ops=(), on_start=None):
    """An mbsync run that finds nothing to pull, with the summary that says so."""
    on_event(mbsync.parse_line("Channels: 1    Boxes: 1    Far: +0 *0 #0 -0    Near: +0"))
    return 0


def _deliver(nm, name: str, mid: str) -> None:
    cur = nm.mail_dir / "INBOX" / "cur"
    cur.mkdir(parents=True, exist_ok=True)
    for d in ("new", "tmp"):
        (cur.parent / d).mkdir(exist_ok=True)
    (cur / name).write_bytes(
        f"From: s@example.test\nSubject: {mid}\nMessage-ID: <{mid}>\n\nbody\n".encode()
    )


def test_a_settled_account_indexes_only_between_mbsync_runs(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    # Indexing while mbsync renames files (new/ to cur/ when mail is read
    # elsewhere) can drop a message, with its labels, from the index. Once the
    # first download has settled, nothing indexes while mbsync runs.
    monkeypatch.setattr(worker, "INDEX_EVERY", 0.05)
    nm = worker.svc.nm
    _deliver(nm, "0.x:2,S", "old@example.test")
    monkeypatch.setattr(mbsync, "run", _settled)
    worker.sync()  # the first sync: settles at once, nothing to pull
    assert not (nm.mail_dir / sync.DOWNLOADING).exists()
    calls: list[bool] = []
    real = worker._index_incrementally
    monkeypatch.setattr(
        worker,
        "_index_incrementally",
        lambda files_moving=False: (calls.append(files_moving), real(files_moving))[1],
    )

    runs: list[int] = []

    def slow_run(config, group, on_event, timeout=0, ops=(), on_start=None):
        if runs:  # the next pass finds nothing more
            return _settled(config, group, on_event)
        runs.append(1)
        _deliver(nm, "1.x:2,S", "late@example.test")
        time.sleep(0.4)  # eight ticks' worth
        on_event(mbsync.parse_line("Channels: 1    Boxes: 1    Far: +0 *0 #0 -0    Near: +1"))
        return 0

    monkeypatch.setattr(mbsync, "run", slow_run)
    worker.sync()
    assert True not in calls  # no tick ran during mbsync
    assert nm.count("tag:inbox") == 2  # and the mail arrived all the same


def test_the_first_download_marker_survives_a_restart_and_goes_when_settled(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    nm = worker.svc.nm
    marker = nm.mail_dir / sync.DOWNLOADING

    def interrupted(config, group, on_event, timeout=0, ops=(), on_start=None):
        _deliver(nm, "1.x:2,S", "first@example.test")
        return 137  # mbsync killed mid-download (a restart): nothing settled

    monkeypatch.setattr(mbsync, "run", interrupted)
    worker.sync()
    assert worker.status.state == "error"
    monkeypatch.setattr(mbsync, "run", _settled)
    nm.new()  # what the next sync's index finds on disk
    assert marker.exists() and nm.count("*") == 1
    # With mail already indexed, the marker still says the download goes on.
    assert worker._first_download_running()
    worker.sync()
    assert not marker.exists() and not worker._first_download_running()


def test_notmuch_new_tolerates_files_moving_when_told(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    from metomail.notmuch import NotmuchError

    class Done:
        returncode, stdout, stderr = 75, b"", b"Unexpected error with file x"

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: Done())
    nm = worker.svc.nm
    assert nm.new(files_moving=True) == ""
    with pytest.raises(NotmuchError):
        nm.new()


def _failing(config, group, on_event, timeout=0, ops=(), on_start=None):
    """A folder that cannot be read: exit 1, nothing pulled."""
    on_event(mbsync.parse_line("Channels: 1    Boxes: 1    Far: +0 *0 #0 -0    Near: +0"))
    return 1


def test_a_folder_that_keeps_failing_ends_the_first_download_after_three_syncs(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    nm = worker.svc.nm
    marker = nm.mail_dir / sync.DOWNLOADING
    _deliver(nm, "0.x:2,S", "first@example.test")
    marker.touch()  # a first download under way
    monkeypatch.setattr(mbsync, "run", _failing)
    worker.sync()
    worker.sync()
    assert worker._first_download_running()  # a failure that may pass
    assert worker.status.error_kind == "partial"
    worker.sync()
    assert not marker.exists() and not worker._first_download_running()


def test_a_first_download_that_makes_progress_goes_on_through_failures(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    # A server that cuts the connection off after a while (throttling): every
    # sync pulls some mail and then fails.
    nm = worker.svc.nm
    n = 0

    def throttled(config, group, on_event, timeout=0, ops=(), on_start=None):
        nonlocal n
        n += 1
        if n % 2 == 0:  # the pass after the one that pulled
            return _failing(config, group, on_event)
        _deliver(nm, f"{n}.x:2,S", f"m{n}@example.test")
        on_event(mbsync.parse_line("Channels: 1    Boxes: 1    Far: +0 *0 #0 -0    Near: +1"))
        return 1

    monkeypatch.setattr(mbsync, "run", throttled)
    for _ in range(5):
        worker.sync()
    assert nm.count("*") == 5
    assert worker._first_download_running()


@pytest.mark.parametrize("run, syncs", [(_settled, 1), (_failing, 3)])
def test_gmails_own_marker_does_not_restart_a_first_download_that_is_over(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker, run, syncs: int
) -> None:
    # FIRST_DOWNLOAD outlives the download while the INBOX mirror still holds
    # mail that All Mail lacks, or while a folder keeps failing.
    nm = worker.svc.nm
    _deliver(nm, "0.x:2,S", "first@example.test")
    (nm.mail_dir / mbsync.FIRST_DOWNLOAD).touch()
    monkeypatch.setattr(mbsync, "run", run)
    assert worker._first_download_running()
    for _ in range(syncs):
        assert worker._first_download_running()
        worker.sync()
    assert not worker._first_download_running()
    worker.sync()
    assert not worker._first_download_running()
    # Once Gmail's marker goes, nothing of ours is left behind.
    (nm.mail_dir / mbsync.FIRST_DOWNLOAD).unlink()
    assert not worker._first_download_running()
    assert not (nm.mail_dir / sync.DOWNLOADING).exists()


def test_a_download_that_never_began_is_not_over(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    """Up to 1.7.1, three syncs in which mbsync could not read its config file ended
    the first download of a Gmail account. Once it could, the mail of hours of
    download was shown at the end only."""
    mail_dir = worker.svc.nm.mail_dir
    mail_dir.mkdir(parents=True, exist_ok=True)
    (mail_dir / mbsync.FIRST_DOWNLOAD).touch()
    monkeypatch.setattr(mbsync, "run", _failing)
    for _ in range(worker.FAILED_SYNCS):
        worker.sync()
    marker = mail_dir / sync.DOWNLOADING
    assert mbsync.read_marker(marker) == mbsync.OVER
    assert worker._first_download_running()
    assert mbsync.read_marker(marker) == 0
    # With a message here, or a folder that mbsync has synced, it had begun.
    marker.write_text(str(mbsync.OVER))
    _deliver(worker.svc.nm, "0.x:2,S", "first@example.test")
    assert not worker._first_download_running()
    shutil.rmtree(mail_dir / "INBOX")
    (mail_dir / "INBOX").mkdir()
    (mail_dir / "INBOX" / mbsync.STATE).touch()
    assert not worker._first_download_running()


def test_a_failing_count_is_not_an_empty_index(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    # Notmuch.count reads a failure as 0; the first-download check must not.
    import metomail.notmuch as notmuch_mod

    real = notmuch_mod.subprocess.run

    def run(argv, *a, **kw):
        if argv[:2] == ["notmuch", "count"]:
            return subprocess.CompletedProcess(argv, 1, b"", b"Error opening database")
        return real(argv, *a, **kw)

    monkeypatch.setattr(notmuch_mod.subprocess, "run", run)
    assert worker.svc.nm.count("*") == 0  # what the old check relied on
    assert not worker._first_download_running()
    assert not (worker.svc.nm.mail_dir / sync.DOWNLOADING).exists()


def test_a_folder_gmail_never_synced_waits_for_all_mail(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    """After the upgrade to 1.4.2, "Messages envoyés" is found for the first
    time: years of sent mail must not hold up what is new."""
    account, mail_dir = worker.svc.account, worker.svc.nm.mail_dir
    account.topology, account.gmail_labels = "allmail", False
    account.roles = {"all": "Tous", "sent": "Messages envoy&AOk-s", "drafts": "Brouillons"}
    for folder in ("Tous", "Brouillons"):
        (mail_dir / folder).mkdir(parents=True)
        (mail_dir / folder / mbsync.STATE).touch()
    configs: list[str] = []

    def run(config, group, on_event, timeout=0, ops=(), on_start=None):
        configs.append(config.read_text())
        return _settled(config, group, on_event)

    monkeypatch.setattr(mbsync, "run", run)
    worker.sync()
    sent = mbsync.local_folder(account, "Messages envoy&AOk-s")
    assert [f'"{sent}"' in text for text in configs] == [False, True]
    assert all('"Tous"' in text and '"Brouillons"' in text for text in configs)
    (mail_dir / sent).mkdir()
    (mail_dir / sent / mbsync.STATE).touch()
    configs.clear()
    worker.sync()
    assert len(configs) == 1 and f'"{sent}"' in configs[0]


def test_a_refused_login_is_tried_once_a_sync(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    from metomail.imap import ImapError

    def refused(*a: object) -> str:
        raise ImapError("The server rejected the password", "auth")

    ran: list[int] = []
    monkeypatch.setattr(sync, "folder_prefix", refused)
    monkeypatch.setattr(mbsync, "run", lambda *a, **kw: ran.append(1) or 0)
    worker.svc.account.prefix = None
    worker.sync()
    assert (worker.status.error_kind, ran) == ("auth", [])


def _box(name: str, near: int, far: int) -> list[str]:
    return [
        f"Opening far side box {name}...",
        f"Opening near side box {name}...",
        "Loading far side box...",
        "Loading near side box...",
        f"near side: {near} messages, 0 recent",
        f"far side: {far} messages, 0 recent",
        "Synchronizing...",
    ]


def test_a_settled_account_reads_its_lists_once_even_when_mail_comes(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    """Each round of mbsync reads the list of every folder, three minutes for
    451,000 messages (live, 2027-01-01), and one new message cost a second."""
    nm = worker.svc.nm
    _deliver(nm, "0.x:2,S", "old@example.test")
    monkeypatch.setattr(mbsync, "run", _settled)
    worker.sync()
    runs: list[int] = []

    def run(config, group, on_event, timeout=0, ops=(), on_start=None):
        runs.append(1)
        for line in _box("INBOX", 1, 2):
            on_event(mbsync.parse_line(line))
        _deliver(nm, "1.x:2,S", "new@example.test")
        on_event(mbsync.parse_line("Channels: 1    Boxes: 1    Far: +0 *0 #0 -0    Near: +1"))
        return 0

    monkeypatch.setattr(mbsync, "run", run)
    worker.sync()
    assert len(runs) == 1 and nm.count("tag:inbox") == 2
    assert worker.svc.store.get_meta("fetched:a")  # it counts as caught up, for imports

    # A round with a failure that still brought mail is tried again, as before.
    runs.clear()
    codes = iter([1, 0])

    def failing(config, group, on_event, timeout=0, ops=(), on_start=None):
        run(config, group, on_event)
        return next(codes)

    monkeypatch.setattr(mbsync, "run", failing)
    worker.sync()
    assert len(runs) == 2


def test_the_status_says_how_far_it_is(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    nm, seen = worker.svc.nm, []
    _deliver(nm, "0.x:2,S", "old@example.test")

    def run(config, group, on_event, timeout=0, ops=(), on_start=None):
        for name in ("INBOX", "Archive"):
            for line in _box(name, 1, 1):
                on_event(mbsync.parse_line(line))
                time.sleep(0.01)
            seen.append(worker.status.to_dict())
        return _settled(config, group, on_event)

    monkeypatch.setattr(mbsync, "run", run)
    worker.sync()
    assert [(s["step"], s["steps"], s["percent"]) for s in seen] == [(2, 3, None)] * 2
    pace = worker.svc.store.get_json("pace:a", {})
    assert set(pace["folders"]) == {"INBOX", "Archive"}
    seen.clear()
    worker.sync()
    first, second = (s["percent"] for s in seen)
    assert 0 < first < second < 100
    assert all(s["percent_of"] == "sync" and s["eta_seconds"] is not None for s in seen)
    done = worker.status.to_dict()
    assert (done["state"], done["step"], done["percent"]) == ("idle", 0, None)
    worker.svc.accounts.delete(worker.svc.account)
    assert worker.svc.store.get_meta("pace:a") is None


def test_an_import_that_waits_for_upload_still_has_mbsync_look_again(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    """A message that has just arrived must not go up a second time."""
    nm = worker.svc.nm
    _deliver(nm, "0.x:2,S", "old@example.test")
    monkeypatch.setattr(mbsync, "run", _settled)
    worker.sync()
    worker.svc.store.enqueue_op("a", "import", {"dest": "INBOX"})
    monkeypatch.setattr(worker, "_upload_imports", lambda offered: None)
    runs: list[int] = []

    def run(config, group, on_event, timeout=0, ops=(), on_start=None):
        if runs.append(1) or len(runs) > 1:
            return _settled(config, group, on_event)
        _deliver(nm, "1.x:2,S", "new@example.test")
        on_event(mbsync.parse_line("Channels: 1    Boxes: 1    Far: +0 *0 #0 -0    Near: +1"))
        return 0

    monkeypatch.setattr(mbsync, "run", run)
    worker.sync()
    assert len(runs) == 2


def test_what_is_queued_while_changes_are_sent_counts_too(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    """ "Sending your changes: 4 of 1", with a time left below zero."""
    store, seen = worker.svc.store, []
    store.enqueue_op("a", "move", {"ids": ["m0@x"], "dest": "Archive"})

    def run_pending(svc, stop, on_applied, **kw):
        for n in range(1, 4):
            [op, *_] = store.pending_ops("a")
            if n < 3:
                store.enqueue_op("a", "move", {"ids": [f"m{n}@x"], "dest": "Archive"})
            store.finish_op(op["id"])
            on_applied(n)
            seen.append(worker.status.to_dict())
        return 3, 0

    monkeypatch.setattr(sync, "run_pending", run_pending)
    monkeypatch.setattr(mbsync, "run", _settled)
    worker.sync()
    assert [(s["done"], s["total"]) for s in seen] == [(1, 2), (2, 3), (3, 3)]
    assert all((s["eta_seconds"] or 0) >= 0 for s in seen)


def test_the_pace_of_another_server_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    def moves_away(offered: int) -> None:  # the user changes the server during an upload
        worker.svc.account = Account(**{**vars(worker.svc.account)})
        worker.svc.store.delete_meta("pace:a")

    def run(config, group, on_event, timeout=0, ops=(), on_start=None):
        for line in _box("INBOX", 1, 1):
            on_event(mbsync.parse_line(line))
        return 0

    monkeypatch.setattr(mbsync, "run", run)
    worker.sync()
    assert worker.svc.store.get_meta("pace:a")
    monkeypatch.setattr(worker, "_upload_imports", moves_away)
    worker.sync()
    assert worker.svc.store.get_meta("pace:a") is None


def test_while_the_server_wants_a_pause_no_percentage_is_shown(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    """It counted on to 99 % and "a few seconds left" while nothing ran, and a
    whole round was still to come."""
    _deliver(worker.svc.nm, "0.x:2,S", "old@example.test")
    limited: list[bool] = []

    def run(config, group, on_event, timeout=0, ops=(), on_start=None):
        for line in _box("INBOX", 1, 1)[: 4 if limited else None]:
            on_event(mbsync.parse_line(line))
        if limited:
            limited.clear()
            on_event(mbsync.parse_line("IMAP error: [OVERQUOTA] Account exceeded command limits"))
            return 1
        return 0

    monkeypatch.setattr(mbsync, "run", run)
    worker.sync()
    limited.append(True)
    seen: list[dict] = []
    monkeypatch.setattr(worker._stop, "wait", lambda s: seen.append(worker.status.to_dict()))
    worker.sync()
    [at] = seen
    assert (at["phase"], at["step"]) == ("rate-limited", 2)
    assert (at["percent"], at["eta_seconds"]) == (None, None)
    assert at["resumes_in"] >= sync.AdaptiveRate.INITIAL_BACKOFF
    assert worker.status.state == "idle"


def test_the_status_says_since_when_a_folder_has_not_synced(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    """ "Will retry" hid a folder that stood still for five months (live, 2027-01-01)."""
    mail_dir = worker.svc.nm.mail_dir
    for name in ("INBOX", "Spam", "Young"):
        (mail_dir / name / "cur").mkdir(parents=True)
    state = mail_dir / "Spam" / mbsync.STATE
    state.touch()
    os.utime(state, (1000, 1000))

    def refused(*names: str):
        def run(config, group, on_event, timeout=0, ops=(), on_start=None):
            for name in names:
                path = mail_dir / name / mbsync.STATE
                on_event(mbsync.parse_line(f"Error: malformed sync state entry at {path}:1"))
            return 1 if names else 0

        return run

    def behind(*names: str) -> dict[str, float]:
        monkeypatch.setattr(mbsync, "run", refused(*names))
        worker.sync()
        return {b["folder"]: b["since"] for b in worker.status.to_dict()["behind"]}

    # Broken before the first sync that looks: when mbsync last wrote to it.
    # One that it never wrote to has never synced.
    assert behind("Spam", "Young") == {"Spam": 1000, "Young": 0}
    assert behind("Spam") == {"Spam": 1000}
    began = time.time()
    assert behind() == {} and worker.status.error == ""
    # Broken since: when it last went well.
    assert began <= behind("Spam")["Spam"] <= time.time()


def _made_anew(mail_dir: Path, name: str, validity: int, *messages: str) -> Path:
    for sub in ("cur", "new", "tmp"):
        (mail_dir / name / sub).mkdir(parents=True, exist_ok=True)
    for message in messages:
        (mail_dir / name / "cur" / message).write_bytes(b"Subject: x\n\nx\n")
    state = mail_dir / name / mbsync.STATE
    state.write_text(
        f"FarUidValidity {validity}\nNearUidValidity 1\nMaxPulledUid 3\nMaxPushedUid 3\n\n3 3 \n"
    )
    return state


def test_a_server_that_numbers_anew_every_time_costs_one_more_pass_and_no_more(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    passes: list[int] = []

    def run(config, group, on_event, timeout=0, ops=(), on_start=None):
        passes.append(1)
        for name in ("INBOX", "Sent"):
            _made_anew(worker.svc.nm.mail_dir, name, len(passes))
        return 0

    worker.svc.nm.mail_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(worker, "_first_download_running", lambda: False)
    monkeypatch.setattr(mbsync, "run", run)
    worker.sync()
    assert len(passes) == 1  # seen for the first time
    worker.sync()
    assert len(passes) == 3
    assert (worker.status.state, worker.status.error) == ("idle", "")


def test_a_mended_folder_hides_no_other_failure(
    monkeypatch: pytest.MonkeyPatch, worker: sync.AccountWorker
) -> None:
    mail_dir = worker.svc.nm.mail_dir
    monkeypatch.setattr(worker, "_first_download_running", lambda: False)
    _made_anew(mail_dir, "Full", 1, "1.x,U=3:2,S")
    anew = "Error: channel a-rest, far side box {}: Unable to recover from UIDVALIDITY change."
    gone = "Error: channel a-rest: far side box Gone cannot be opened anymore."
    (mail_dir / "Gone").mkdir()

    def sync_with(*lines: str) -> tuple[int, str, list[dict]]:
        state = _made_anew(mail_dir, "Empty", 1)
        passes = []

        def run(config, group, on_event, timeout=0, ops=(), on_start=None):
            passes.append(1)
            said = [line for line in lines if "Empty" not in line or state.exists()]
            for line in said:
                on_event(mbsync.parse_line(line))
            return 1 if said else 0

        monkeypatch.setattr(mbsync, "run", run)
        worker.sync()
        return len(passes), worker.status.error, worker.status.to_dict()["behind"]

    empty, full = anew.format("Empty"), anew.format("Full")
    assert sync_with(empty) == (2, "", [])
    passes, error, behind = sync_with(empty, gone)
    assert (passes, [b["folder"] for b in behind]) == (2, ["Gone"])
    assert error == f"Some messages could not be synced; will retry. ({gone})"
    passes, error, behind = sync_with(full, gone)
    assert (passes, [(b["folder"], b["anew"]) for b in behind]) == (
        1,
        [("Full", True), ("Gone", False)],
    )
    assert error == f"Some messages could not be synced; will retry. ({gone})"
    passes, error, behind = sync_with(empty, full)
    assert (passes, [b["folder"] for b in behind]) == (2, ["Full"])
    assert error.startswith("Not synced: Full. Deleted and made again on the server")
    assert mbsync.count_messages(mail_dir / "Full") == 1
