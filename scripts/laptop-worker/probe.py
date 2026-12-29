"""Exercise the pinned Laptop route without opening a native session or sending a prompt."""
import hashlib
import json
from pathlib import Path
import subprocess
import uuid

import bridge


def units():
    output = subprocess.check_output([
        "systemctl", "--user", "show", "vk-exec-codex-*.service",
        "-p", "InvocationID", "-p", "SubState",
    ], text=True, timeout=5)
    result = set()
    for block in output.strip().split("\n\n"):
        fields = dict(row.split("=", 1) for row in block.splitlines() if "=" in row)
        if fields.get("SubState") == "running":
            result.add(fields["InvocationID"])
    return result


def main():
    request = {"probe": True, "nonce": str(uuid.uuid4()),
               "bridge": hashlib.sha256(Path(bridge.__file__).read_bytes()).hexdigest()}
    before = units()
    reply = subprocess.run(bridge.SSH, input=json.dumps(request) + "\n",
                           text=True, capture_output=True, timeout=45, check=True)
    after = units()
    data = json.loads(reply.stdout)
    bridge.require(data["probe"] == request["nonce"] and data["runtime_verified"] is True
                   and data["uid"] > 0 and data["native_started"] is False, "invalid probe")
    print(json.dumps({**data, "unchanged_server_units": len(before & after),
                      "evidence": "transport only"}))


if __name__ == "__main__":
    main()
