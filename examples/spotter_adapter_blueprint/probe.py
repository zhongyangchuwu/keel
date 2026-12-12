"""Invented numbers, no hardware inspection."""


def run(request):
    return {name: {"free": 32768, "pids": []} for name in request["devices"]}
