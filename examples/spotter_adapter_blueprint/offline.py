"""A deterministic substitute for a paid service and a simulator."""


def run(request):
    data = {"seed": request["item"]["seed"], "roles": request["roles"]}
    if request["stage"] == "decide":
        data["action"] = request["parents"]["prepare"]["data"]["seed"] % 5
        data["reader"] = request["params"]["reader"]
    if request["stage"] == "replay":
        data["applied"] = request["parents"]["decide"]["data"]["action"]
    if request["stage"] == "audit":
        parents = request["parents"]
        data["matches"] = parents["replay"]["data"]["applied"] == parents["decide"]["data"]["action"]
    return {
        "status": "ok",
        "key": request["key"],
        "contract": request["contract"],
        "data": data,
        "usage": {"input": 23, "output": 7} if request["cost"] else {"input": 0, "output": 0},
    }
