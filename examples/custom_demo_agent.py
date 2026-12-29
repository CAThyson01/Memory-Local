"""Read a continue handoff on stdin and emit one candidate checkpoint on stdout."""
import json
import sys
import uuid


def respond(packet):
    if not isinstance(packet, dict) or packet.get("schema") != "memory.handoff/1":
        raise ValueError("Expected a memory.handoff/1 object")
    if packet.get("mode") != "continue" or packet.get("delivery_kind") != "full":
        raise ValueError("Only full continue packets support this demo")
    for name in ("packet_id", "project_id", "base_revision", "objective"):
        if not isinstance(packet.get(name), str) or not packet[name].strip():
            raise ValueError("Missing or invalid " + name)
    return {
        "schema": "memory.checkpoint/1",
        "checkpoint_id": uuid.uuid4().hex,
        "acked_packet_id": packet["packet_id"],
        "project_id": packet["project_id"],
        "base_revision": packet["base_revision"],
        "next_steps": ["Review the project objective and confirm the next experiment."],
    }


if __name__ == "__main__":
    try:
        result = respond(json.loads(sys.stdin.buffer.read().decode("utf-8-sig")))
        sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + "\n").encode())
    except ValueError as error:
        sys.exit(str(error))
