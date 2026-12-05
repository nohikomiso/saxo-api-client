import json
import struct

RESET_SUBSCRIPTIONS_REF = "_resetsubscriptions"
HEARTBEAT_REF = "_heartbeat"
_WS_CONNECT_PATH = "/oapi/streaming/ws/connect"


def build_ws_connect_url(
    ws_base_url: str,
    context_id: str,
    *,
    message_id: int | None = None,
) -> str:
    """Build the Saxo WebSocket streaming URL without duplicating the connect path."""
    base = ws_base_url.rstrip("/")
    url = f"{base}?contextId={context_id}" if base.endswith(_WS_CONNECT_PATH) else f"{base}{_WS_CONNECT_PATH}?contextId={context_id}"
    if message_id is not None:
        url += f"&messageid={message_id}"
    return url


def decode_ws_msg(raw):
    """decode a websocket message and return the decoded message.

    Since the stream may contain messages from different sources
    identified by the referenceId, the message is returned as
    a dict:

     ::

        { 'refId': '...',
            'msg': ...
         }

    The value assigned to msg can be parsed JSON data, so a dict, or
    a string.
    """
    while raw:
        (msgIdentifier,), raw = struct.unpack_from("Q", raw[:8]), raw[8 + 2 :]
        # (Reserved,), raw = struct.unpack_from("h", raw[:2]), raw[2:]

        (Srefid,), raw = struct.unpack_from("B", raw[:1]), raw[1:]
        FS = f"{Srefid}s"
        (refid,), raw = struct.unpack_from(FS, raw[:Srefid]), raw[Srefid:]
        (payloadFmt,), raw = struct.unpack_from("B", raw[:1]), raw[1:]
        (payloadSize,), raw = struct.unpack_from("i", raw[:4]), raw[4:]

        FS = f"{payloadSize}s"
        (payload,) = struct.unpack_from(FS, raw[:payloadSize])

        msg = {"refid": str(refid, "utf-8"), "msgId": msgIdentifier}

        if payloadFmt == 0:
            msg.update({"msg": json.loads(str(payload, "utf-8"))})
            # msg.update({'msg': json.loads(str(payload).decode('utf-8'))})

        else:
            msg.update({"msg": payload})

        raw = raw[payloadSize:]

        yield msg
