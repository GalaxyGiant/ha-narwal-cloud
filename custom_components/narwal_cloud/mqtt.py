"""Minimal MQTT 5 command transport for Narwal Cloud."""

from __future__ import annotations

import asyncio
import ssl
import uuid
from urllib.parse import urlparse


class NarwalMqttError(Exception):
    """The Narwal broker rejected or failed a command connection."""


_SSL_CONTEXT: ssl.SSLContext | None = None


async def _async_get_ssl_context() -> ssl.SSLContext:
    """Create and cache the default TLS context outside the event loop."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        _SSL_CONTEXT = await asyncio.to_thread(ssl.create_default_context)
    return _SSL_CONTEXT


def _varint(value: int) -> bytes:
    output = bytearray()
    while True:
        encoded = value % 128
        value //= 128
        if value:
            encoded |= 0x80
        output.append(encoded)
        if not value:
            return bytes(output)


def _field(value: str) -> bytes:
    encoded = value.encode("utf-8")
    return len(encoded).to_bytes(2, "big") + encoded


def _protobuf_string(field_number: int, value: str) -> bytes:
    encoded = value.encode("utf-8")
    return _varint((field_number << 3) | 2) + _varint(len(encoded)) + encoded


def _protobuf_varint(field_number: int, value: int) -> bytes:
    return _varint(field_number << 3) + _varint(value)


def _protobuf_message(field_number: int, value: bytes) -> bytes:
    return _varint((field_number << 3) | 2) + _varint(len(value)) + value


def _task_payload(
    client_uuid: str,
    response_topic: str,
    command_body: bytes = b"",
) -> bytes:
    response = (
        _protobuf_string(1, response_topic)
        + _protobuf_string(2, str(uuid.uuid4()))
    )
    protobuf = (
        _protobuf_string(1, client_uuid)
        + _protobuf_string(2, client_uuid)
        + _varint((5 << 3) | 2)
        + _varint(len(response))
        + response
    )
    # Narwal frames the common request header, then appends the command-specific
    # protobuf body outside that declared header length.
    return b"\x01" + _varint(len(protobuf)) + protobuf + command_body


def _easy_clean_body(
    room_ids: list[int],
    mode: int = 1,
    suction: int = 2,
    humidity: int = 2,
    cycles: int = 1,
    room_templates: dict[int, bytes] | None = None,
    precision: int = 1,
) -> bytes:
    """Build a room plan using fields verified against all five app modes."""
    if mode not in range(1, 6):
        raise ValueError(f"Unsupported Narwal cleaning mode: {mode}")
    if suction not in range(1, 4) or humidity not in range(1, 4):
        raise ValueError("Narwal suction and humidity must be between 1 and 3")
    if cycles not in range(1, 4):
        raise ValueError("Narwal cleaning cycles must be between 1 and 3")
    if precision not in range(1, 3):
        raise ValueError("Narwal cleaning precision must be 1 or 2")

    body = _protobuf_varint(1, mode) + _protobuf_varint(2, 1)
    for room_id in room_ids:
        if mode == 1 and room_templates and room_id in room_templates:
            body += _protobuf_message(3, room_templates[room_id])
            continue
        room = _protobuf_varint(1, room_id)
        if mode == 1:
            settings = (
                _protobuf_varint(1, 2)
                + _protobuf_varint(2, 1)
                + _protobuf_varint(3, 2)
                + _protobuf_varint(4, 1)
            )
            room += _protobuf_varint(2, 3) + _protobuf_message(6, settings)
        elif mode == 2:
            settings = _protobuf_varint(1, suction) + _protobuf_varint(2, cycles)
            room += _protobuf_varint(2, 1) + _protobuf_message(4, settings)
        elif mode == 3:
            settings = (
                _protobuf_varint(1, precision)
                + _protobuf_varint(2, cycles)
                + _protobuf_varint(3, humidity)
            )
            room += _protobuf_varint(2, 1) + _protobuf_message(5, settings)
        elif mode == 4:
            settings = (
                _protobuf_varint(1, suction)
                + _protobuf_varint(2, cycles)
                + _protobuf_varint(3, humidity)
                + _protobuf_varint(4, cycles)
            )
            room += _protobuf_varint(2, 1) + _protobuf_message(6, settings)
        else:
            vacuum = (
                _protobuf_varint(1, suction) + _protobuf_varint(2, cycles)
            )
            mop = (
                _protobuf_varint(1, precision)
                + _protobuf_varint(2, cycles)
                + _protobuf_varint(3, humidity)
            )
            settings = _protobuf_message(1, vacuum) + _protobuf_message(2, mop)
            room += _protobuf_varint(2, 1) + _protobuf_message(7, settings)
        body += _protobuf_message(3, room)
    return body


def _start_clean_body(
    room_ids: list[int],
    mode: int = 4,
    suction: int = 2,
    humidity: int = 2,
    cycles: int = 1,
    precision: int = 1,
    map_id: int = 1,
) -> bytes:
    """Build a ``clean/start_clean`` StartClean_Request protobuf for Z10 Ultra+.

    Schema:
      StartClean_Request { 1: CleanTask }
      CleanTask { 1: map_id, 2: repeated CleanItem, 3: TaskOption, 5: task_type }
      CleanItem { 1: ZoneOption{1: 1, 2: room_id}, 2: CleanParam, 3: order }
      CleanParam { 1: mode, 2: fan_level, 3: mop_strength, 4: mop_humidity,
                   5: sweep_time, 6: mop_time, 7: sweep_mop_sync_time,
                   8: overlap_level, 9: enable_smart_mode }
    """
    if mode not in range(1, 6):
        raise ValueError(f"Unsupported Narwal cleaning mode: {mode}")
    if suction not in range(1, 4) or humidity not in range(1, 4):
        raise ValueError("Narwal suction and humidity must be between 1 and 3")
    if cycles not in range(1, 4):
        raise ValueError("Narwal cleaning cycles must be between 1 and 3")
    if precision not in range(1, 3):
        raise ValueError("Narwal cleaning precision must be 1 or 2")

    smart_mode = mode == 1
    if mode == 2:
        task_type, param_mode, pass_tags = 1, 2, (5,)
    elif mode == 3:
        task_type, param_mode, pass_tags = 2, 3, (6,)
    elif mode == 5:
        task_type, param_mode, pass_tags = 3, 5, (5, 6)
    else:
        # mode == 4 (Vacuum & Mop) or mode == 1 (Freo Mind smart mode)
        task_type, param_mode, pass_tags = 4, 4, (7,)

    task_bytes = _protobuf_varint(1, max(1, int(map_id)))
    for order, room_id in enumerate(room_ids, start=1):
        zone = _protobuf_varint(1, 1) + _protobuf_varint(2, room_id)
        param = (
            _protobuf_varint(1, param_mode)
            + _protobuf_varint(2, suction)
            + _protobuf_varint(3, 1)
            + _protobuf_varint(4, humidity)
        )
        for tag in pass_tags:
            param += _protobuf_varint(tag, cycles)
        param += _protobuf_varint(8, precision)
        if smart_mode:
            param += _protobuf_varint(9, 1)
        item = (
            _protobuf_message(1, zone)
            + _protobuf_message(2, param)
            + _protobuf_varint(3, order)
        )
        task_bytes += _protobuf_message(2, item)
    task_option = _protobuf_varint(1, 1) if smart_mode else b""
    task_bytes += _protobuf_message(3, task_option)
    task_bytes += _protobuf_varint(5, task_type)
    return _protobuf_message(1, task_bytes)


def _force_end_body() -> bytes:
    """Build the task termination body captured from the official app."""
    return _protobuf_message(2, b"\x01\x02")


def _active_robot_body() -> bytes:
    """Build the Freo activation body captured from the official app."""
    return (
        _protobuf_message(
            1,
            _protobuf_varint(1, 10000)
            + _protobuf_varint(2, 10000)
            + _protobuf_varint(3, 10000)
            + _protobuf_varint(8, 0),
        )
        + _protobuf_varint(2, 60000)
        + _protobuf_varint(3, 0)
    )


async def _read_varint(reader: asyncio.StreamReader) -> int:
    value = 0
    multiplier = 1
    for _ in range(4):
        encoded = (await reader.readexactly(1))[0]
        value += (encoded & 0x7F) * multiplier
        if not encoded & 0x80:
            return value
        multiplier *= 128
    raise NarwalMqttError("Narwal returned an invalid MQTT packet")


def _mqtt_publish_payload(packet_body: bytes) -> bytes:
    """Extract the application payload from an MQTT 5 PUBLISH packet body."""
    if len(packet_body) < 3:
        raise NarwalMqttError("Narwal returned a truncated MQTT response")
    topic_size = int.from_bytes(packet_body[:2], "big")
    position = 2 + topic_size
    if position >= len(packet_body):
        raise NarwalMqttError("Narwal returned an invalid MQTT response topic")

    # All requests and responses used here are QoS 0, so there is no packet ID.
    property_size = 0
    multiplier = 1
    for _ in range(4):
        if position >= len(packet_body):
            raise NarwalMqttError("Narwal returned invalid MQTT properties")
        encoded = packet_body[position]
        position += 1
        property_size += (encoded & 0x7F) * multiplier
        if not encoded & 0x80:
            break
        multiplier *= 128
    else:
        raise NarwalMqttError("Narwal returned invalid MQTT properties")
    position += property_size
    if position > len(packet_body):
        raise NarwalMqttError("Narwal returned truncated MQTT properties")
    return packet_body[position:]


def _mqtt_publish_topic(packet_body: bytes) -> str:
    """Extract a PUBLISH topic so interleaved responses can be ignored."""
    if len(packet_body) < 2:
        return ""
    topic_size = int.from_bytes(packet_body[:2], "big")
    if len(packet_body) < 2 + topic_size:
        return ""
    return packet_body[2 : 2 + topic_size].decode("utf-8", errors="replace")


async def _async_request_once(
    broker_url: str,
    access_token: str,
    client_uuid: str,
    product_id: str,
    device_id: str,
    topic_suffix: str,
    command_body: bytes = b"",
    *,
    response_required: bool = True,
) -> bytes:
    """Publish one request and return its matching response payload."""
    responses = await _async_request_sequence(
        broker_url,
        access_token,
        client_uuid,
        product_id,
        device_id,
        ((topic_suffix, command_body, response_required),),
    )
    return responses[0]


async def _async_request_sequence(
    broker_url: str,
    access_token: str,
    client_uuid: str,
    product_id: str,
    device_id: str,
    requests: tuple[tuple[str, bytes, bool], ...],
    capture_topic_suffix: str | None = None,
) -> tuple[bytes, ...]:
    """Publish requests in order over one MQTT session."""
    parsed = urlparse(broker_url)
    host = parsed.hostname
    if not host:
        raise NarwalMqttError("Narwal returned an invalid broker address")
    port = parsed.port or 8883
    client_id = f"app_{client_uuid}_{uuid.uuid4()}"

    connect_variable = (
        _field("MQTT")
        + bytes([5, 0xC2])
        + (30).to_bytes(2, "big")
        + b"\x00"
    )
    connect_payload = (
        _field(client_id) + _field(client_uuid) + _field(access_token)
    )
    connect_body = connect_variable + connect_payload
    connect_packet = b"\x10" + _varint(len(connect_body)) + connect_body

    context = await _async_get_ssl_context()
    writer: asyncio.StreamWriter | None = None
    stage = "connect"
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                host,
                port,
                ssl=context,
                server_hostname=host,
            ),
            timeout=15,
        )
        writer.write(connect_packet)
        await writer.drain()
        stage = "CONNACK header"
        packet_type = (await asyncio.wait_for(reader.readexactly(1), timeout=15))[0] >> 4
        remaining = await asyncio.wait_for(_read_varint(reader), timeout=15)
        stage = "CONNACK body"
        body = await asyncio.wait_for(reader.readexactly(remaining), timeout=15)
        if packet_type != 2 or len(body) < 2 or body[1] != 0:
            raise NarwalMqttError("Narwal rejected the MQTT session")

        # The official app establishes these broadcast subscriptions before
        # activating the robot. Older Freo firmware does not answer get_map
        # unless this receiving session has advertised the live map/status
        # topics first.
        broadcast_suffixes = (
            "status/robot_base_status",
            "status/working_status",
            "upgrade/upgrade_status",
            "status/download_status",
            "map/display_map",
            "status/time_line_status",
            "status/point_navi_plan_traj",
            "developer/planning_debug_info",
        )
        broadcast_subscribe_body = b"\xff\xfe\x00" + b"".join(
            _field(f"/{product_id}/{device_id}/{suffix}") + b"\x00"
            for suffix in broadcast_suffixes
        )
        broadcast_subscribe_packet = (
            b"\x82"
            + _varint(len(broadcast_subscribe_body))
            + broadcast_subscribe_body
        )
        writer.write(broadcast_subscribe_packet)
        await writer.drain()
        stage = "broadcast SUBACK header"
        packet_type = (
            await asyncio.wait_for(reader.readexactly(1), timeout=15)
        )[0] >> 4
        remaining = await asyncio.wait_for(_read_varint(reader), timeout=15)
        stage = "broadcast SUBACK body"
        await asyncio.wait_for(reader.readexactly(remaining), timeout=15)
        if packet_type != 9:
            raise NarwalMqttError(
                "Narwal rejected the broadcast subscriptions"
            )

        responses: list[bytes] = []
        for packet_id, (topic_suffix, command_body, response_required) in enumerate(
            requests, start=1
        ):
            topic = f"/{product_id}/{device_id}/{topic_suffix}"
            if topic_suffix == "common/notify_app_event":
                response_topic = (
                    f"/{product_id}/{device_id}/general/service/response"
                )
            else:
                response_topic = (
                    f"{topic}/response" if response_required else ""
                )
            command_payload = _task_payload(
                client_uuid, response_topic, command_body
            )
            publish_body = _field(topic) + b"\x00" + command_payload
            publish_packet = (
                b"\x30" + _varint(len(publish_body)) + publish_body
            )

            # The official app subscribes to each response topic before
            # publishing. Keeping activation and map/plan requests on this
            # same connection is required by older Freo cloud firmware.
            if response_required:
                subscribe_body = (
                    packet_id.to_bytes(2, "big")
                    + b"\x00"
                    + _field(response_topic)
                    + b"\x00"
                )
                subscribe_packet = (
                    b"\x82" + _varint(len(subscribe_body)) + subscribe_body
                )
                writer.write(subscribe_packet)
                await writer.drain()
                stage = f"{topic_suffix} SUBACK header"
                while True:
                    packet_type = (
                        await asyncio.wait_for(
                            reader.readexactly(1), timeout=15
                        )
                    )[0] >> 4
                    remaining = await asyncio.wait_for(
                        _read_varint(reader), timeout=15
                    )
                    stage = f"{topic_suffix} SUBACK body"
                    await asyncio.wait_for(
                        reader.readexactly(remaining), timeout=15
                    )
                    if packet_type == 9:
                        break

            writer.write(publish_packet)
            await writer.drain()
            if not response_required:
                responses.append(b"")
                continue
            # The activation response is asynchronous in the official app.
            # Its subscription must remain active, but waiting here can
            # deadlock older Freo firmware before the map request is sent.
            if topic_suffix in {
                "common/active_robot_publish",
                "common/notify_app_event",
                "status/get_device_base_status",
            }:
                responses.append(b"")
                if topic_suffix == "common/active_robot_publish":
                    # Captures show roughly 0.6-0.8 s before the app sends its
                    # wake/read burst. The activation response itself remains
                    # asynchronous and may arrive between later SUBACKs.
                    await asyncio.sleep(1)
                continue
            stage = f"{topic_suffix} response header"
            while True:
                packet_type = (
                    await asyncio.wait_for(
                        reader.readexactly(1), timeout=15
                    )
                )[0] >> 4
                remaining = await asyncio.wait_for(
                    _read_varint(reader), timeout=15
                )
                stage = f"{topic_suffix} response body"
                response_packet = await asyncio.wait_for(
                    reader.readexactly(remaining), timeout=15
                )
                if (
                    packet_type == 3
                    and _mqtt_publish_topic(response_packet) == response_topic
                ):
                    break
            responses.append(_mqtt_publish_payload(response_packet))

        if capture_topic_suffix:
            capture_topic = (
                f"/{product_id}/{device_id}/{capture_topic_suffix}"
            )
            stage = f"{capture_topic_suffix} broadcast"
            while True:
                packet_type = (
                    await asyncio.wait_for(reader.readexactly(1), timeout=15)
                )[0] >> 4
                remaining = await asyncio.wait_for(
                    _read_varint(reader), timeout=15
                )
                packet = await asyncio.wait_for(
                    reader.readexactly(remaining), timeout=15
                )
                if (
                    packet_type == 3
                    and _mqtt_publish_topic(packet) == capture_topic
                ):
                    responses.append(_mqtt_publish_payload(packet))
                    break

        return tuple(responses)
    except (OSError, TimeoutError, asyncio.IncompleteReadError) as err:
        raise NarwalMqttError(
            f"Unable to send the Narwal command during {stage}"
        ) from err
    finally:
        if writer is not None:
            try:
                writer.write(b"\xE0\x00")
                await writer.drain()
            except (OSError, ConnectionError):
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, ConnectionError):
                pass


async def async_request(
    broker_url: str,
    access_token: str,
    client_uuid: str,
    product_id: str,
    device_id: str,
    topic_suffix: str,
    command_body: bytes = b"",
    *,
    activate_robot: bool = False,
    response_required: bool = True,
) -> bytes:
    """Send a request, optionally activating app-style robot publishing first."""
    if activate_robot:
        responses = await _async_request_sequence(
            broker_url,
            access_token,
            client_uuid,
            product_id,
            device_id,
            (
                (
                    "common/active_robot_publish",
                    _active_robot_body(),
                    True,
                ),
                ("common/notify_app_event", b"\x08\x01", True),
                ("status/get_device_base_status", b"", True),
                (topic_suffix, command_body, response_required),
            ),
        )
        return responses[-1]
    return await _async_request_once(
        broker_url,
        access_token,
        client_uuid,
        product_id,
        device_id,
        topic_suffix,
        command_body,
        response_required=response_required,
    )


async def async_request_base_status(
    broker_url: str,
    access_token: str,
    client_uuid: str,
    product_id: str,
    device_id: str,
) -> bytes:
    """Request and capture the robot's asynchronous base-status broadcast."""
    responses = await _async_request_sequence(
        broker_url,
        access_token,
        client_uuid,
        product_id,
        device_id,
        (
            ("common/active_robot_publish", _active_robot_body(), True),
            ("common/notify_app_event", b"\x08\x01", True),
            ("status/get_device_base_status", b"", True),
        ),
        capture_topic_suffix="status/robot_base_status",
    )
    return responses[-1]


async def async_request_display_map(
    broker_url: str,
    access_token: str,
    client_uuid: str,
    product_id: str,
    device_id: str,
) -> bytes:
    """Capture one live ``map/display_map`` broadcast while the robot is active."""
    responses = await _async_request_sequence(
        broker_url,
        access_token,
        client_uuid,
        product_id,
        device_id,
        (
            ("common/active_robot_publish", _active_robot_body(), True),
            ("common/notify_app_event", b"\x08\x01", True),
        ),
        capture_topic_suffix="map/display_map",
    )
    return responses[-1]


PROBE_BROADCAST_SUFFIXES = (
    "status/robot_base_status",
    "status/working_status",
    "status/time_line_status",
    "report/clean_report",
    "clean/report",
)

# Read-only history/report requests seen in Narwal app and robot traffic.
# Anything else is rejected so the diagnostic cannot send control commands.
PROBE_REQUEST_SUFFIXES = (
    "info/get_clean_time_line",
    "report/clean_report",
    "clean/report",
    "clean/current_clean_task/get",
)


async def async_probe(
    broker_url: str,
    access_token: str,
    client_uuid: str,
    product_id: str,
    device_id: str,
    request_suffixes: tuple[str, ...],
    listen_seconds: float,
) -> list[tuple[str, bytes]]:
    """Send read-only requests and collect every message for a time window.

    Returns ``(topic suffix, payload)`` pairs in arrival order. Unlike the
    command helpers this never waits for one specific response, so silent
    firmware simply produces fewer messages instead of a timeout error.
    """
    for suffix in request_suffixes:
        if suffix not in PROBE_REQUEST_SUFFIXES:
            raise ValueError(f"Unsupported Narwal probe topic: {suffix}")

    parsed = urlparse(broker_url)
    host = parsed.hostname
    if not host:
        raise NarwalMqttError("Narwal returned an invalid broker address")
    port = parsed.port or 8883
    client_id = f"app_{client_uuid}_{uuid.uuid4()}"
    base = f"/{product_id}/{device_id}/"

    connect_body = (
        _field("MQTT")
        + bytes([5, 0xC2])
        + (30).to_bytes(2, "big")
        + b"\x00"
        + _field(client_id)
        + _field(client_uuid)
        + _field(access_token)
    )

    requests: list[tuple[str, bytes, str]] = [
        (
            "common/active_robot_publish",
            _active_robot_body(),
            f"{base}common/active_robot_publish/response",
        ),
        ("common/notify_app_event", b"\x08\x01", f"{base}general/service/response"),
    ]
    requests.extend(
        (suffix, b"", f"{base}{suffix}/response") for suffix in request_suffixes
    )
    subscriptions = [f"{base}{suffix}" for suffix in PROBE_BROADCAST_SUFFIXES]
    subscriptions.extend(
        response for _, _, response in requests if response not in subscriptions
    )

    loop = asyncio.get_running_loop()
    captured: list[tuple[str, bytes]] = []
    context = await _async_get_ssl_context()
    writer: asyncio.StreamWriter | None = None
    stage = "connect"

    async def _read_packet(timeout: float) -> tuple[int, bytes]:
        packet_type = (
            await asyncio.wait_for(reader.readexactly(1), timeout=timeout)
        )[0] >> 4
        remaining = await asyncio.wait_for(_read_varint(reader), timeout=15)
        body = await asyncio.wait_for(reader.readexactly(remaining), timeout=15)
        return packet_type, body

    def _capture(packet_type: int, body: bytes) -> None:
        if packet_type != 3:
            return
        topic = _mqtt_publish_topic(body)
        suffix = topic[len(base) :] if topic.startswith(base) else topic
        captured.append((suffix, _mqtt_publish_payload(body)))

    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=context, server_hostname=host),
            timeout=15,
        )
        writer.write(b"\x10" + _varint(len(connect_body)) + connect_body)
        await writer.drain()
        stage = "CONNACK"
        packet_type, body = await _read_packet(15)
        if packet_type != 2 or len(body) < 2 or body[1] != 0:
            raise NarwalMqttError("Narwal rejected the MQTT session")

        subscribe_body = b"\xff\xfd\x00" + b"".join(
            _field(topic) + b"\x00" for topic in subscriptions
        )
        writer.write(b"\x82" + _varint(len(subscribe_body)) + subscribe_body)
        await writer.drain()
        stage = "SUBACK"
        while True:
            packet_type, body = await _read_packet(15)
            if packet_type == 9:
                break
            _capture(packet_type, body)

        stage = "requests"
        for index, (suffix, command_body, response_topic) in enumerate(requests):
            payload = _task_payload(client_uuid, response_topic, command_body)
            publish_body = _field(base + suffix) + b"\x00" + payload
            writer.write(b"\x30" + _varint(len(publish_body)) + publish_body)
            await writer.drain()
            if index == 0:
                # Match the app's pause between activation and its read burst.
                await asyncio.sleep(1)

        stage = "listen"
        deadline = loop.time() + listen_seconds
        while (remaining_time := deadline - loop.time()) > 0:
            try:
                packet_type, body = await _read_packet(remaining_time)
            except TimeoutError:
                break
            _capture(packet_type, body)
        return captured
    except (OSError, TimeoutError, asyncio.IncompleteReadError) as err:
        raise NarwalMqttError(
            f"Unable to run the Narwal probe during {stage}"
        ) from err
    finally:
        if writer is not None:
            try:
                writer.write(b"\xE0\x00")
                await writer.drain()
            except (OSError, ConnectionError):
                pass
            writer.close()
            try:
                await writer.wait_closed()
            except (OSError, ConnectionError):
                pass


async def async_publish_task_command(
    broker_url: str,
    access_token: str,
    client_uuid: str,
    product_id: str,
    device_id: str,
    action: str,
    room_ids: list[int] | None = None,
    *,
    mode: int = 1,
    suction: int = 2,
    humidity: int = 2,
    cycles: int = 1,
    precision: int = 1,
    map_id: int = 1,
    room_templates: dict[int, bytes] | None = None,
) -> None:
    """Publish one captured task command using a short-lived MQTT session."""
    if action not in {
        "pause",
        "resume",
        "start_clean",
        "easy_clean_start",
        "force_end",
        "recall",
        "wash_and_dry_mop",
        "finish_station",
    }:
        raise ValueError(f"Unsupported Narwal task action: {action}")

    activate = False
    if action == "start_clean":
        topic_suffix = "clean/start_clean"
        command_body = _start_clean_body(
            room_ids or [],
            mode=mode,
            suction=suction,
            humidity=humidity,
            cycles=cycles,
            precision=precision,
            map_id=map_id,
        )
        activate = True
    elif action == "easy_clean_start":
        topic_suffix = "clean/easy_clean/start"
        command_body = _easy_clean_body(
            room_ids or [],
            mode,
            suction,
            humidity,
            cycles,
            room_templates,
            precision=precision,
        )
    elif action == "force_end":
        topic_suffix = "task/force_end"
        command_body = _force_end_body()
    elif action == "recall":
        topic_suffix = "supply/recall"
        command_body = b""
    elif action == "wash_and_dry_mop":
        topic_suffix = "supply/wash_and_dry_mop"
        command_body = b""
    elif action == "finish_station":
        topic_suffix = "task/force_end"
        command_body = b""
    else:
        topic_suffix = f"task/{action}"
        command_body = b""
    await async_request(
        broker_url,
        access_token,
        client_uuid,
        product_id,
        device_id,
        topic_suffix,
        command_body,
        activate_robot=activate,
        response_required=action != "finish_station",
    )
