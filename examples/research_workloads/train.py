"""Four CPU ranks coordinate on a real loopback socket. No accelerator runtime."""

import json
import os
import signal
import socket
import sys
import time
from contextlib import ExitStack
from pathlib import Path

stopping = False


def request_save(signum, frame):
    global stopping
    stopping = True


def publish(root, step):
    temporary = root / "writing"
    temporary.write_text(json.dumps({"step": step}))
    temporary.replace(root / f"step-{step}.json")


def save(root, rank, step):
    time.sleep(0.18)
    assert stopping
    (root / f"rank-{rank}.saved").write_text(str(step))
    print("graceful save", step)


def follow(address, root, rank, start):
    until = time.monotonic() + 10
    while True:
        try:
            peer = socket.create_connection(address, 10)
            break
        except ConnectionRefusedError:
            if time.monotonic() >= until:
                raise
            time.sleep(0.02)
    with peer:
        peer.sendall(bytes([rank]))
        step = start
        while True:
            flag = peer.recv(1)
            if flag == b"D":
                return
            assert flag in (b"S", b"G")
            step += 1
            if flag == b"S":
                save(root, rank, step)
                peer.sendall(b"K")
                return


def main():
    signal.signal(signal.SIGUSR1, request_save)
    root = Path(os.environ["KEEL_CHECKPOINT_DIR"])
    count, delay = int(sys.argv[1]), float(sys.argv[2])
    mask = os.environ["CUDA_VISIBLE_DEVICES"].split(",")
    world = int(os.environ["WORLD_SIZE"])
    rank = int(os.environ["RANK"])
    assert len(set(mask)) == len(mask) == world == 4
    assert os.environ["NCCL_DEBUG"] == "WARN"
    assert int(os.environ["LOCAL_RANK"]) == rank
    assert os.environ["KEEL_GPU_INDICES"] == "0,1,2,3"
    previous = os.environ["KEEL_RESUME_DIR"]
    start = max((json.loads(p.read_bytes())["step"] for p in root.glob("step-*.json")), default=0)
    assert previous or not start
    address = os.environ["MASTER_ADDR"], int(os.environ["MASTER_PORT"])
    if rank:
        return follow(address, root, rank, start)
    with socket.socket() as listener, ExitStack() as stack:
        listener.bind(address)
        listener.listen()
        listener.settimeout(10)
        peers = [stack.enter_context(listener.accept()[0]) for _ in range(world - 1)]
        for peer in peers:
            peer.settimeout(10)
        assert {peer.recv(1) for peer in peers} == {bytes([i]) for i in range(1, world)}
        print("bound", listener.getsockname(), "cards", mask, "resume", start)
        for step in range(start + 1, count + 1):
            time.sleep(delay)
            publish(root, step)
            print("published", step)
            flag = b"S" if stopping else b"G"
            for peer in peers:
                peer.sendall(flag)
            if flag == b"S":
                save(root, rank, step)
                assert all(peer.recv(1) == b"K" for peer in peers)
                (root / "saved").write_text(str(step))
                return
        for peer in peers:
            peer.sendall(b"D")


if __name__ == "__main__":
    main()
