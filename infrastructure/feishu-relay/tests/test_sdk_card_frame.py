"""Offline protocol regression for lark-oapi 1.7.5 EVENT and CARD data frames."""

from __future__ import annotations

import base64
import json
import unittest
from unittest.mock import AsyncMock, Mock

import pytest

lark = pytest.importorskip("lark_oapi")
from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
from lark_oapi.event.dispatcher_handler import EventDispatcherHandler
from lark_oapi.ws.client import Client
from lark_oapi.ws.const import (
    HEADER_MESSAGE_ID,
    HEADER_SEQ,
    HEADER_SUM,
    HEADER_TRACE_ID,
    HEADER_TYPE,
)
from lark_oapi.ws.enum import FrameType, MessageType
from lark_oapi.ws.pb.pbbp2_pb2 import Frame


class CardFrameTests(unittest.IsolatedAsyncioTestCase):
    async def _run_frame(self, message_type):
        callback = Mock(return_value=P2CardActionTriggerResponse({
            "toast": {"type": "success", "content": "Received"},
        }))
        dispatcher = (
            EventDispatcherHandler.builder("", "")
            .register_p2_card_action_trigger(callback)
            .build()
        )
        client = Client("test-app", "test-secret", log_level=lark.LogLevel.ERROR, event_handler=dispatcher)
        write_message = AsyncMock()
        client._write_message = write_message

        frame = Frame(SeqID=0, LogID=0, service=1, method=FrameType.DATA.value)
        for key, value in {
            HEADER_MESSAGE_ID: "test-message",
            HEADER_TRACE_ID: "test-trace",
            HEADER_SUM: "1",
            HEADER_SEQ: "0",
            HEADER_TYPE: message_type.value,
        }.items():
            frame.headers.add(key=key, value=value)
        frame.payload = json.dumps({
            "schema": "2.0",
            "header": {
                "event_type": "card.action.trigger",
                "create_time": "1800000000000",
                "event_id": "evt_sandbox_fixture",
            },
            "event": {
                "operator": {"open_id": "ou_sandbox_fixture"},
                "context": {"open_chat_id": "oc_sandbox_fixture", "open_message_id": "om_sandbox_fixture"},
                "action": {"value": {"quant_environment": "sandbox", "action": "center"}},
            },
        }).encode()

        await client._handle_message(frame.SerializeToString())
        callback.assert_called_once()
        event = callback.call_args.args[0]
        self.assertEqual(event.event.action.value, {"quant_environment": "sandbox", "action": "center"})
        envelope = json.loads(lark.JSON.marshal(event))
        self.assertEqual(envelope["schema"], "2.0")
        self.assertEqual(envelope["header"]["event_type"], "card.action.trigger")
        self.assertEqual(envelope["header"]["create_time"], "1800000000000")
        self.assertEqual(envelope["event"]["context"]["open_message_id"], "om_sandbox_fixture")
        write_message.assert_awaited_once()

        reply = Frame()
        reply.ParseFromString(write_message.await_args.args[0])
        response = json.loads(reply.payload)
        self.assertEqual(response["code"], 200)
        body = json.loads(base64.b64decode(response["data"]))
        self.assertEqual(body["toast"], {"type": "success", "content": "Received"})

    async def test_event_frame_dispatches_and_replies(self):
        await self._run_frame(MessageType.EVENT)

    async def test_card_frame_dispatches_and_replies(self):
        await self._run_frame(MessageType.CARD)


if __name__ == "__main__":
    unittest.main()
