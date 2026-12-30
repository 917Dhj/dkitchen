import json
import os
import re
import sys


def respond(event):
    result = {"decision": "allow"}
    call = event.get("toolCall", {})
    if not os.environ.get("ORCA_AGENT_SESSION_ID", "").strip() or call.get("name") != "run_command":
        return result
    command = call.get("args", {}).get("CommandLine")
    pattern = (
        r"ding watch --via orca-bot --for "
        r"(?:[\w.（）][\w.（）-]*|'[\w.（）()][\w.（）() -]*') "
        r"--until-ready --generation [1-9][0-9]*"
    )
    if isinstance(command, str) and (command == "ding watch" or re.fullmatch(pattern, command)):
        result["overwrite"] = {"IsDaemon": True, "WaitMsBeforeAsync": 500}
    return result


if __name__ == "__main__":
    print(json.dumps(respond(json.load(sys.stdin))))
