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


def test_owner_inspection_identity_is_explicit_and_idempotent(monkeypatch):
    import pytest

    from quant_agent_bridge._primitives import BridgeError

    relay = Path(__file__).resolve().parents[2] / "infrastructure/feishu-relay"
    monkeypatch.syspath_prepend(str(relay))
    from send_sandbox_overview import inspection_delivery_identity

    config = "a" * 64
    assert inspection_delivery_identity(config) == config
    first = inspection_delivery_identity(config, "owner-review-1")
    assert len(first) == 64 and first != config
    assert first == inspection_delivery_identity(config, "owner-review-1")
    assert first != inspection_delivery_identity(config, "owner-review-2")
    assert first != inspection_delivery_identity("b" * 64, "owner-review-1")
    with pytest.raises(BridgeError, match="SANDBOX_INSPECTION_ID_INVALID"):
        inspection_delivery_identity(config, "../invalid")
