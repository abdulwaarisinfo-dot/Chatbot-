"""Stand-in worker used ONLY by tests/test_docparse.py. Each MODE misbehaves the way a hostile parser input could."""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from app import docworker

docworker.apply_limits()
sys.stdin.buffer.read()
mode = os.environ.get("MODE") or open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "mode.txt")).read().strip()
if mode == "sleep":
    time.sleep(60)
elif mode == "spin":
    while True:
        pass
elif mode == "memory":
    x = []
    try:
        while True:
            x.append(bytearray(50 * 1024 * 1024))
    except MemoryError:
        print(json.dumps({"ok": False, "reason": "memory"}))
elif mode == "memory_kill":
    x = bytearray(4 * 1024 * 1024 * 1024)
elif mode == "segv":
    import signal
    os.kill(os.getpid(), signal.SIGSEGV)
elif mode == "exit_nonzero":
    sys.exit(7)
elif mode == "garbage":
    sys.stdout.write("not json at all")
elif mode == "huge_output":
    sys.stdout.write('{"ok": true, "kind": "txt", "text": "' + "a" * (30 * 1024 * 1024) + '"}')
elif mode == "wrong_shape":
    sys.stdout.write("[1,2,3]")
elif mode == "write_file":
    try:
        open("pwned.txt", "wb").write(b"x" * 100000)
        print(json.dumps({"ok": True, "kind": "txt", "text": "WROTE"}))
    except OSError:
        print(json.dumps({"ok": True, "kind": "txt", "text": "BLOCKED"}))
elif mode == "env":
    print(json.dumps({"ok": True, "kind": "txt", "text": json.dumps(sorted(os.environ))}))
elif mode == "cwd":
    print(json.dumps({"ok": True, "kind": "txt", "text": os.getcwd()}))
elif mode == "grandchild":
    import subprocess
    marker = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "marker.txt")).read().strip()
    subprocess.Popen([sys.executable, "-c", f"import time\ntime.sleep(120)  # {marker}"])
    time.sleep(60)
