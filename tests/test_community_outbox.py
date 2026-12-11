"""The Discord bridge: outbox delivery rules and the deleted-poll crash."""

import importlib.util
import pathlib

import pytest

_spec = importlib.util.spec_from_file_location(
    "community_sync",
    pathlib.Path(__file__).resolve().parents[1] / "scripts" / "community" / "sync.py",
)
sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync)


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    posts = []
    monkeypatch.setattr(sync, "push_queue", lambda q, msg: None)
    monkeypatch.setattr(sync, "send", lambda ch, text, **kw: posts.append((ch, text, kw)))
    return sync.Queue(str(tmp_path)), posts


def test_outbox_posts_once(bridge):
    q, posts = bridge
    q.save({"channel_id": sync.CHAT, "content": "hi", "nonce": "a", "reply_to": "5"},
           "results", "outbox", "one.json")
    assert sync.deliver_outbox(q) == 1
    assert sync.deliver_outbox(q) == 0
    assert posts[0][0] == sync.CHAT
    assert posts[0][2]["reply_to"] == "5"


def test_outbox_refuses_unknown_channel(bridge):
    q, posts = bridge
    q.save({"channel_id": "123", "content": "hi", "nonce": "a"},
           "results", "outbox", "bad.json")
    assert sync.deliver_outbox(q) == 0
    assert posts == []


def test_role_ping_only_in_announcements(bridge):
    q, posts = bridge
    for name, channel in (("a", sync.ANNOUNCEMENTS), ("b", sync.CHAT)):
        q.save({"channel_id": channel, "content": "news", "nonce": "n",
                "ping_everyone_role": True}, "results", "outbox", name + ".json")
    sync.deliver_outbox(q)
    by_channel = {ch: kw["ping_roles"] for ch, _, kw in posts}
    assert by_channel[sync.ANNOUNCEMENTS] == [sync.HUMAN_ROLE]
    assert by_channel[sync.CHAT] == []


def test_deleted_poll_does_not_crash_tally(bridge, monkeypatch):
    q, posts = bridge
    q.save({"items": [{"suggestion_id": "s1", "message_id": "9", "question": "?"}],
            "channel_id": "1", "tallied": False}, "ballots", "b.json")
    q.save({"status": "voting"}, "suggestions", "s1.json")

    def gone(*a, **kw):
        raise RuntimeError("GET /channels/1/messages/9 -> 404 Unknown Message")

    monkeypatch.setattr(sync, "api", gone)
    state = {"open_ballot": "b"}
    assert sync.tally_ballot(q, state) is True
    assert state["open_ballot"] is None
    assert q.load("suggestions", "s1.json")["status"] == "void"
    assert posts == []
