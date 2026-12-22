"""A transport that proves the status command never constructs or reaches a network seam."""

from __future__ import annotations

CONSTRUCTIONS = 0
REQUESTS = 0


class RefusingTransport:
    def __init__(self, **_: object) -> None:
        global CONSTRUCTIONS
        CONSTRUCTIONS += 1

    def get(self, url: str) -> bytes:
        del url
        global REQUESTS
        REQUESTS += 1
        raise AssertionError("mip status must not make a transport request")


def reset() -> None:
    global CONSTRUCTIONS, REQUESTS
    CONSTRUCTIONS = 0
    REQUESTS = 0
