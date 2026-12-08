from pathlib import Path


def test_sender_exit_requires_terminal_provider_ack(monkeypatch):
    relay = Path(__file__).resolve().parents[2] / "infrastructure/feishu-relay"
    monkeypatch.syspath_prepend(str(relay))
    from send_sandbox_overview import provider_acknowledged

    assert provider_acknowledged(
        {"status": "SENT", "delivery_status": "SENT", "message_id": "om_valid"}
    )
    assert provider_acknowledged(
        {"status": "ALREADY_SENT", "delivery_status": "SENT", "message_id": "om_valid"}
    )
    assert not provider_acknowledged(
        {"status": "SENT", "delivery_status": "AMBIGUOUS", "message_id": "om_valid"}
    )
    assert not provider_acknowledged({"status": "SENT", "delivery_status": "SENT"})
    assert not provider_acknowledged(
        {"status": "UNKNOWN_DELIVERY", "delivery_status": "AMBIGUOUS", "message_id": "om_valid"}
    )
