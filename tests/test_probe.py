"""Tests for the history probe and schema-less payload description."""

from __future__ import annotations

import asyncio
import struct

from test_auth import _load_modules

_load_modules()

import sys  # noqa: E402

MQTT = sys.modules["narwal_cloud.mqtt"]
PROTOCOL = sys.modules["narwal_cloud.protocol"]


def _body() -> bytes:
    room = MQTT._protobuf_varint(1, 3) + MQTT._protobuf_string(3, "주방")
    return (
        MQTT._protobuf_varint(1, 1)
        + MQTT._protobuf_message(2, room)
        + MQTT._protobuf_message(2, MQTT._protobuf_varint(1, 4))
        + b"\x1d"
        + struct.pack("<f", 12.5)
        + MQTT._protobuf_message(4, b"\x00\xff\xfe")
    )


def test_describe_payload_flattens_unknown_fields() -> None:
    payload = MQTT._task_payload("client", "/p/d/x/response", _body())
    described = PROTOCOL.describe_payload(payload)
    assert described["size"] == len(payload)
    assert described["header"]["1"] == "client"
    assert described["fields"] == {
        "1": 1,
        "2[0].1": 3,
        "2[0].3": "주방",
        "2[1].1": 4,
        "3": 12.5,
        "4": "hex:00fffe",
    }


class _Writer:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None


def _publish(topic: str, payload: bytes) -> bytes:
    body = MQTT._field(topic) + b"\x00" + payload
    return b"\x30" + MQTT._varint(len(body)) + body


def test_probe_collects_messages_until_listen_window_ends() -> None:
    async def run() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(b"\x20\x03\x00\x00\x00")
        reader.feed_data(b"\x90\x03\xff\xfd\x00")
        reader.feed_data(
            _publish(
                "/p/d/info/get_clean_time_line/response",
                MQTT._task_payload("c", "", _body()),
            )
        )
        reader.feed_data(_publish("/p/d/report/clean_report", b"\x18\x2a"))
        writer = _Writer()
        original = MQTT.asyncio.open_connection

        async def _open(*_args, **_kwargs):
            return reader, writer

        MQTT.asyncio.open_connection = _open
        try:
            messages = await MQTT.async_probe(
                "mqtts://broker.example:8883",
                "token",
                "client",
                "p",
                "d",
                ("info/get_clean_time_line",),
                0.3,
            )
        finally:
            MQTT.asyncio.open_connection = original
        assert [topic for topic, _ in messages] == [
            "info/get_clean_time_line/response",
            "report/clean_report",
        ]
        assert b"/p/d/info/get_clean_time_line" in writer.data
        assert b"/p/d/report/clean_report" in writer.data

    asyncio.run(run())


def test_probe_rejects_control_topics() -> None:
    async def run() -> None:
        try:
            await MQTT.async_probe(
                "mqtts://broker.example", "t", "c", "p", "d", ("task/force_end",), 1
            )
        except ValueError:
            return
        raise AssertionError("control topic was accepted")

    asyncio.run(run())


if __name__ == "__main__":
    test_describe_payload_flattens_unknown_fields()
    test_probe_collects_messages_until_listen_window_ends()
    test_probe_rejects_control_topics()
    print("probe tests passed")
