"""Windows only: a server whose terminal was closed must still be able to start a browser."""

import os
import subprocess
import sys
import time

import pytest

CHILD = """
import sys, time
sys.path[:0] = {path!r}
from app.research.browser_agent import BrowserAgent
print("ready", flush=True)
sys.stdin.readline()
with BrowserAgent(20):
    print("browser started", flush=True)
"""


@pytest.mark.skipif(sys.platform != "win32", reason="Consoles that can disappear exist only on Windows")
def test_browser_starts_after_the_console_is_gone():
    hidden = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=subprocess.SW_HIDE)
    # The base interpreter is used because the launcher of a virtual environment would own the console.
    child = subprocess.Popen(
        [os.path.join(sys.base_prefix, "python.exe"), "-c", CHILD.format(path=[os.getcwd(), *sys.path])],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        condition = f"Name='conhost.exe' and ParentProcessId={child.pid}"
        query = f'(Get-CimInstance Win32_Process -Filter "{condition}").ProcessId'
        host = subprocess.run(["powershell", "-NoProfile", "-Command", query], capture_output=True, text=True).stdout
        subprocess.run(["taskkill", "/F", "/PID", str(int(host))], capture_output=True, check=True)
        time.sleep(0.5)
        output, _ = child.communicate("go\n", timeout=60)
        assert "browser started" in output, output[-1500:]
    finally:
        child.kill()
