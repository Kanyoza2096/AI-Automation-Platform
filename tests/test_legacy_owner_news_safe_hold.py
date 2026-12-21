"""Legacy owner news/trending commands must stop at Director safe-hold."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from routes import owner as bang_owner
from routes import owner_commands as slash_owner


@pytest.mark.parametrize(
    ("command", "expected_entry", "expected_label"),
    [
        ("cmd_news", "owner_command_news", "News"),
        ("cmd_technews", "owner_command_news", "technology"),
        ("cmd_malawinews", "owner_command_news", "malawi"),
        ("cmd_trending", "owner_command_trending", "Trending"),
    ],
)
def test_bang_owner_news_and_trending_commands_are_held(
    monkeypatch, command, expected_entry, expected_label
):
    hold = Mock(return_value={"error": "workspace-scoped Director intake required"})
    monkeypatch.setattr(bang_owner.scheduler, "hold_legacy_news", hold)
    send = Mock()
    monkeypatch.setattr(bang_owner.facebook, "send_message", send)
    monkeypatch.setattr(
        bang_owner,
        "submit_task",
        lambda function, *args: function(*args),
    )

    handler = bang_owner.OwnerCommands.__new__(bang_owner.OwnerCommands)
    getattr(handler, command)("sender-1")

    hold.assert_called_once_with(expected_entry)
    messages = [call.args[1] for call in send.call_args_list]
    assert any("held" in message.lower() for message in messages)
    assert any(expected_label.lower() in message.lower() for message in messages)
    assert not any("published" in message.lower() for message in messages)
    assert not any("queued" in message.lower() for message in messages)


def test_slash_news_command_reports_hold_without_claiming_publication(monkeypatch):
    facebook = Mock()
    scheduler = Mock()
    scheduler.post_news_now.return_value = "held: workspace-scoped Director intake required"
    monkeypatch.setattr(
        slash_owner,
        "submit_task",
        lambda function, *args: function(*args),
    )

    handler = slash_owner.OwnerCommands(
        facebook_service=facebook,
        post_scheduler=scheduler,
    )
    handler._cmd_news("sender-2", "")

    scheduler.post_news_now.assert_called_once_with()
    sent = [call.args[1] for call in facebook.send_message.call_args_list]
    assert any("held" in message.lower() for message in sent)
    assert not any("published" in message.lower() for message in sent)


def test_legacy_post_now_fallback_reports_safe_hold_not_queued(monkeypatch):
    scheduler = SimpleNamespace(
        post_now=Mock(return_value="held: Director intake required")
    )
    handler = slash_owner.OwnerCommands.__new__(slash_owner.OwnerCommands)
    handler._post_scheduler = scheduler
    replies = []
    handler._reply = lambda sender_id, message: replies.append(message)

    monkeypatch.setattr(
        slash_owner,
        "submit_task",
        lambda function, *args: function(*args),
    )

    handler._run_post_now("sender-3")

    scheduler.post_now.assert_called_once_with()
    assert any("held" in message.lower() for message in replies)
    assert not any("queued" in message.lower() for message in replies)
    assert not any("published" in message.lower() for message in replies)


@pytest.mark.parametrize("held_result", [
    {"ok": False, "held": True, "reason_code": "director_content_intake_required",
     "error": "workspace-scoped Director intake required"},
])
def test_bang_owner_post_command_reports_safe_hold(monkeypatch, held_result):
    monkeypatch.setattr(bang_owner.scheduler, "run_content_now", Mock(return_value=held_result))
    send = Mock()
    monkeypatch.setattr(bang_owner.facebook, "send_message", send)
    monkeypatch.setattr(
        bang_owner, "submit_task", lambda function, *args: function(*args)
    )

    handler = bang_owner.OwnerCommands.__new__(bang_owner.OwnerCommands)
    handler.cmd_post("sender-post")

    messages = [call.args[1] for call in send.call_args_list]
    assert any("checking governed content intake" in message.lower() for message in messages)
    assert any("held" in message.lower() for message in messages)
    assert not any("publishing" in message.lower() for message in messages)
    assert not any("published" in message.lower() for message in messages)


def test_slash_owner_post_command_reports_safe_hold(monkeypatch):
    facebook = Mock()
    scheduler = Mock()
    scheduler.run_content_now.return_value = {
        "ok": False, "held": True,
        "reason_code": "director_content_intake_required",
        "error": "workspace-scoped Director intake required",
    }
    monkeypatch.setattr(
        slash_owner, "submit_task", lambda function, *args: function(*args)
    )

    handler = slash_owner.OwnerCommands(
        facebook_service=facebook, post_scheduler=scheduler
    )
    handler._cmd_post("sender-post", "")

    sent = [call.args[1] for call in facebook.send_message.call_args_list]
    assert any("checking governed content intake" in message.lower() for message in sent)
    assert any("held" in message.lower() for message in sent)
    assert not any("publishing" in message.lower() for message in sent)
    assert not any("published" in message.lower() for message in sent)
