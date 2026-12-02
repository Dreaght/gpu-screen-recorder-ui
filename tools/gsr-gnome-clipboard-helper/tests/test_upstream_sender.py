#!/usr/bin/env python3
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import signal

BUILD_DIR = "/home/dreaght/CLionProjects/gpu-screen-recorder-ui/buildDir"
GSR_UI_BIN = f"{BUILD_DIR}/gsr-ui"
SCREENSHOTS_DIR = os.path.expanduser("~/Pictures")
PROBE_LOG = "/tmp/gsr_upstream_probe.log"

MOCK_HELPER_CODE = f"""#!/usr/bin/env python3
import array, os, socket

sock = socket.fromfd(3, socket.AF_UNIX, socket.SOCK_SEQPACKET)
sock.setblocking(True)

with open({PROBE_LOG!r}, "w", buffering=1) as log:
    log.write("HELPER_STARTED\\n")
    while True:
        data, ancdata, _, _ = sock.recvmsg(1, socket.CMSG_LEN(4))
        if not data:
            log.write("EOF\\n")
            break
        op = data.pop(0) if isinstance(data, list) else int.from_bytes(data, "little")
        if op == 0:
            log.write("OP_CLEAR\\n")
        elif op == 1:
            fds = array.array("i")
            for level, ctype, cdata in ancdata:
                if level == socket.SOL_SOCKET and ctype == socket.SCM_RIGHTS:
                    fds.frombytes(cdata)
            for fd in fds:
                size = os.fstat(fd).st_size
                log.write(f"OP_SET_FD size={{size}}\\n")
                os.close(fd)
"""


def find_newest_file(directory: str, since_mtime: float) -> str | None:
    newest_path = None
    newest_mtime = since_mtime
    for root, _, files in os.walk(directory):
        for name in files:
            if name.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                full = os.path.join(root, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                if st.st_mtime > newest_mtime and st.st_size > 0:
                    newest_mtime = st.st_mtime
                    newest_path = full
    return newest_path


def run_case(copy_to_clipboard: bool):
    xdg_config = tempfile.mkdtemp(prefix="gsr-upstream-cfg-")
    bin_dir = tempfile.mkdtemp(prefix="gsr-upstream-bin-")
    mock_bin = os.path.join(bin_dir, "gsr-gnome-clipboard-helper")

    with open(mock_bin, "w") as f:
        f.write(MOCK_HELPER_CODE)
    os.chmod(mock_bin, stat.S_IRWXU)

    if os.path.exists(PROBE_LOG):
        os.unlink(PROBE_LOG)

    config_dir = os.path.join(xdg_config, "gpu-screen-recorder")
    os.makedirs(config_dir, exist_ok=True)
    real_cfg = os.path.expanduser("~/.config/gpu-screen-recorder/config_ui")
    if os.path.exists(real_cfg):
        with open(real_cfg, "r") as f:
            cfg_text = f.read()
        cfg_text = cfg_text.replace(
            '"save_screenshot_to_clipboard": true',
            f'"save_screenshot_to_clipboard": {"true" if copy_to_clipboard else "false"}',
        ).replace(
            '"save_screenshot_to_clipboard": false',
            f'"save_screenshot_to_clipboard": {"true" if copy_to_clipboard else "false"}',
        )
        with open(os.path.join(config_dir, "config_ui"), "w") as f:
            f.write(cfg_text)

    env = os.environ.copy()
    env.update({
        "XDG_CONFIG_HOME": xdg_config,
        "XDG_CURRENT_DESKTOP": "GNOME",
        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
    })

    print(f"\n=== Case: save_screenshot_to_clipboard={copy_to_clipboard} ===")
    print("Take ONE screenshot in gsr-ui now...")
    ui_proc = subprocess.Popen([GSR_UI_BIN], env=env)
    start_mtime = time.time()

    try:
        saved_file = None
        while ui_proc.poll() is None and saved_file is None:
            saved_file = find_newest_file(SCREENSHOTS_DIR, start_mtime)
            time.sleep(0.1)

        assert saved_file is not None, "gsr-ui exited before saving a screenshot"
        time.sleep(0.3)
        disk_size = os.stat(saved_file).st_size

        with open(PROBE_LOG, "r") as f:
            log_contents = f.read()

        print(f"Saved file: {saved_file} ({disk_size} bytes)")
        print(f"Probe log:\n{log_contents.strip()}")

        if copy_to_clipboard:
            assert f"OP_SET_FD size={disk_size}" in log_contents, (
                f"FAIL: gsr-ui did NOT send FD when save_screenshot_to_clipboard=true!"
            )
            print("PASS [gsr-ui sent matching FD over socket]")
        else:
            assert "OP_SET_FD" not in log_contents, (
                "FAIL: gsr-ui sent FD even though save_screenshot_to_clipboard=false!"
            )
            print("PASS [gsr-ui respected save_screenshot_to_clipboard=false]")
    finally:
        if ui_proc.poll() is None:
            ui_proc.send_signal(signal.SIGINT)
            try:
                ui_proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                ui_proc.kill()
                ui_proc.wait()
        subprocess.run(["pkill", "-9", "-x", "gsr-ui"], capture_output=True)
        time.sleep(0.3)
        shutil.rmtree(xdg_config, ignore_errors=True)
        shutil.rmtree(bin_dir, ignore_errors=True)


if __name__ == "__main__":
    run_case(copy_to_clipboard=False)
    run_case(copy_to_clipboard=True)
    print("\nAll upstream sender integration tests passed!")
