from unittest.mock import patch

from flask import Flask


def test_public_discussion_bot(monkeypatch):
    from bot_api import bp
    from app_core.community import repositories as repo

    app = Flask(__name__)
    app.register_blueprint(bp)
    client = app.test_client()
    path = "/api/bot/discussions"
    headers = {"X-Bot-Secret": "synthetic"}
    monkeypatch.delenv("BOT_API_SECRET", raising=False)
    assert client.get(path, headers=headers).status_code == 503
    monkeypatch.setenv("BOT_API_SECRET", "synthetic")
    monkeypatch.setenv("DEVLOG_AUTHOR_USER_ID", "17")
    assert client.get(path).status_code == 403
    assert client.post(path).status_code == 403
    with patch.object(repo, "public_discussion_feed", return_value={}) as read:
        assert client.get(path, headers=headers).cache_control.no_store
        read.assert_called_once_with(17)
    with patch.object(repo, "reply_to_latest", return_value=None) as post:
        data = dict(thread=2, latest=3, reply="Thanks")
        for extra in [dict(author=4), dict(thread=True), dict(latest=-1), dict(reply="@all"),
                      dict(reply=" "), dict(reply="https://invalid"), dict(reply="a"*481)]:
            assert client.post(path, headers=headers, json={**data, **extra}).status_code == 400
        post.assert_not_called()
        assert client.post(path, headers=headers, json=data).status_code == 409
        post.assert_called_once_with(2, 3, 17, "Affairs and Order team (automated) — Thanks")
        post.return_value = {"id": 4}
        assert client.post(path, headers=headers, json=data).json == {"id": "4"}
