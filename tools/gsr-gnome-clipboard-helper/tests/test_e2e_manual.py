#!/usr/bin/env python3
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
import base64
import json
import signal
from pathlib import Path

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
BUILD_DIR = "buildDir"
GSR_UI_BIN = f"{BUILD_DIR}/gsr-ui"
HELPER_BUILD_BIN = f"{BUILD_DIR}/gsr-gnome-clipboard-helper"
ROOT_TEST_BIN = "/tmp/gsr-gnome-clipboard-helper-e2e-root"
EXTENSION_UUID = "gpu-screen-recorder-clipboard@dec05eba.com"
EXTENSION_SOURCE_DIR = str(REPO_ROOT / "tools/gsr-gnome-clipboard-helper/extension")
DBUS_DEST = "com.dec05eba.gpu_screen_recorder.Clipboard"

# Update if your gsr-ui saves screenshots elsewhere
SCREENSHOTS_DIR = os.path.expanduser("~/Pictures")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def prepare_root_owned_helper() -> str:
    shutil.copy2(HELPER_BUILD_BIN, ROOT_TEST_BIN)
    os.chmod(ROOT_TEST_BIN, 0o755)
    if os.stat(ROOT_TEST_BIN).st_uid != 0:
        subprocess.run(["sudo", "chown", "root:root", ROOT_TEST_BIN], check=True)
    return ROOT_TEST_BIN


def find_newest_png(directory: str, since_mtime: float) -> tuple[str, float] | None:
    newest_path = None
    newest_mtime = since_mtime
    if not os.path.isdir(directory):
        return None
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
    return (newest_path, newest_mtime) if newest_path else None


def eval_gnome_shell(bus: Gio.DBusConnection, js: str):
    ok, res = bus.call_sync(
        "org.gnome.Shell",
        "/org/gnome/Shell",
        "org.gnome.Shell",
        "Eval",
        GLib.Variant("(s)", (js,)),
        GLib.VariantType("(bs)"),
        Gio.DBusCallFlags.NONE,
        2000,
        None,
    ).unpack()
    assert ok, f"GNOME Shell Eval failed: {res}"
    return json.loads(res) if res else None


def read_gnome_shell_clipboard_bytes(mime: str) -> bytes | None:
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    eval_gnome_shell(bus, f"""
        const St = imports.gi.St;
        const GLib = imports.gi.GLib;
        globalThis.__gsrClipB64 = null;
        St.Clipboard.get_default().get_content(St.ClipboardType.CLIPBOARD, {json.dumps(mime)}, (_cb, out) => {{
            globalThis.__gsrClipB64 = out ? GLib.base64_encode(out.toArray()) : '';
        }});
        'started';
    """)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        b64_data = eval_gnome_shell(bus, "globalThis.__gsrClipB64;")
        if b64_data is not None:
            return base64.b64decode(b64_data) if b64_data else None
        time.sleep(0.05)
    return None


MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

def wait_for_matching_clipboard(filepath: str, expected_bytes: bytes, timeout: float = 5.0) -> bytes:
    ext = Path(filepath).suffix.lower()
    mime = MIME_BY_EXT.get(ext, "image/png")
    expected_hash = sha256_bytes(expected_bytes)

    deadline = time.monotonic() + timeout
    last_clip = None
    while time.monotonic() < deadline:
        clip_data = read_gnome_shell_clipboard_bytes(mime)
        if clip_data is not None:
            last_clip = clip_data
            if sha256_bytes(last_clip) == expected_hash:
                return last_clip
        time.sleep(0.1)

    if last_clip is None:
        raise AssertionError(f"Timed out waiting for {mime} on GNOME Shell clipboard after saving {filepath}")
    raise AssertionError(
        f"SHA256 mismatch for {filepath} ({mime}): disk={len(expected_bytes)}B vs clip={len(last_clip)}B"
    )


def setup_sandbox_dirs() -> tuple[str, str, str]:
    sandbox_root = tempfile.mkdtemp(prefix="gsr-e2e-sandbox-")
    xdg_config_home = os.path.join(sandbox_root, "config")
    xdg_data_home = os.path.join(sandbox_root, "data")
    os.makedirs(xdg_config_home, exist_ok=True)
    os.makedirs(xdg_data_home, exist_ok=True)

    config_dir = os.path.join(xdg_config_home, "gpu-screen-recorder")
    os.makedirs(config_dir, exist_ok=True)
    real_config = os.path.expanduser("~/.config/gpu-screen-recorder/config_ui")
    if os.path.exists(real_config):
        shutil.copy2(real_config, os.path.join(config_dir, "config_ui"))
    else:
        with open(os.path.join(config_dir, "config_ui"), "w") as f:
            f.write('{"screenshot": {"save_screenshot_to_clipboard": true, "save_screenshot_to_disk": true}}')

    return sandbox_root, xdg_config_home, xdg_data_home


def wait_for_dbus_owner(bus: Gio.DBusConnection, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            owner = bus.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "GetNameOwner",
                GLib.Variant("(s)", (DBUS_DEST,)),
                GLib.VariantType("(s)"),
                Gio.DBusCallFlags.NONE,
                500,
                None,
            )
            if owner:
                return
        except GLib.Error:
            pass
        time.sleep(0.1)
    raise TimeoutError(f"Timed out waiting for D-Bus name {DBUS_DEST}")


def stop_gsr_ui(ui_proc: subprocess.Popen):
    if ui_proc.poll() is None:
        ui_proc.send_signal(signal.SIGINT)
        try:
            ui_proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            ui_proc.kill()
            ui_proc.wait()
    subprocess.run(["pkill", "-9", "-x", "gsr-ui"], capture_output=True)


@contextmanager
def isolated_gnome_shell(allow_exe: str, xdg_config_home: str, xdg_data_home: str):
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = xdg_config_home
    env["XDG_DATA_HOME"] = xdg_data_home
    env["GSR_CLIPBOARD_TEST_ALLOW_EXE"] = allow_exe
    env["GSR_CLIPBOARD_EXTENSION_SOURCE_DIR"] = EXTENSION_SOURCE_DIR

    shell_proc = subprocess.Popen(
        ["gnome-shell", "--headless", "--virtual-monitor", "1280x720", "--unsafe-mode"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                bus.call_sync(
                    "org.gnome.Shell",
                    "/org/gnome/Shell",
                    "org.gnome.Shell.Extensions",
                    "ListExtensions",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    500,
                    None,
                )
                break
            except GLib.Error:
                time.sleep(0.1)
        else:
            raise TimeoutError("Timed out waiting for gnome-shell D-Bus service")

        # In Phase 2 (when extension is already installed), wait until GNOME Shell finishes scanning it on disk
        ext_dir = os.path.join(xdg_data_home, "gnome-shell", "extensions", EXTENSION_UUID)
        if os.path.exists(ext_dir):
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                try:
                    ext_dict, = bus.call_sync(
                        "org.gnome.Shell",
                        "/org/gnome/Shell",
                        "org.gnome.Shell.Extensions",
                        "GetExtensionInfo",
                        GLib.Variant("(s)", (EXTENSION_UUID,)),
                        GLib.VariantType("(a{sv})"),
                        Gio.DBusCallFlags.NONE,
                        500,
                        None,
                    ).unpack()
                    if ext_dict:
                        break
                except GLib.Error:
                    pass
                time.sleep(0.1)

        yield env, bus
    finally:
        shell_proc.terminate()
        try:
            shell_proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            shell_proc.kill()
            shell_proc.wait()
        subprocess.run(["pkill", "-9", "-x", "gsr-ui"], capture_output=True)


def main():
    subprocess.run(["pkill", "-9", "-x", "gsr-ui"], capture_output=True)

    if os.environ.get("GSR_IN_DBUS_SESSION") != "1":
        env = os.environ.copy()
        env.update({"GSR_IN_DBUS_SESSION": "1"})
        os.execvpe("dbus-run-session", ["dbus-run-session", sys.executable, os.path.abspath(__file__)], env)

    helper_bin = prepare_root_owned_helper()
    bin_dir = tempfile.mkdtemp(prefix="gsr-e2e-bin-")
    os.symlink(helper_bin, os.path.join(bin_dir, "gsr-gnome-clipboard-helper"))
    sandbox_root, xdg_config_home, xdg_data_home = setup_sandbox_dirs()
    installed_ext_dir = os.path.join(xdg_data_home, "gnome-shell", "extensions", EXTENSION_UUID)

    try:
        # Phase 1: Fresh machine -> helper installs extension files into XDG_DATA_HOME
        with isolated_gnome_shell(helper_bin, xdg_config_home, xdg_data_home) as (shell_env, _):
            ui_env = shell_env.copy()
            ui_env["PATH"] = f"{bin_dir}:{ui_env.get('PATH', '')}"
            ui_env["XDG_CURRENT_DESKTOP"] = "GNOME"

            ui_proc = subprocess.Popen([GSR_UI_BIN], env=ui_env)
            try:
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    assert ui_proc.poll() is None, f"gsr-ui exited early with code {ui_proc.returncode}"
                    if os.path.isfile(os.path.join(installed_ext_dir, "extension.js")):
                        break
                    time.sleep(0.05)

                assert os.path.isfile(os.path.join(installed_ext_dir, "extension.js")), (
                    "Phase 1 failed: helper did not install extension.js on first launch"
                )
                print("PASS [Phase 1 - Helper automatically installed GNOME extension]")
            finally:
                stop_gsr_ui(ui_proc)

        # Phase 2: Simulated user relog -> GNOME Shell loads extension & helper enables it
        with isolated_gnome_shell(helper_bin, xdg_config_home, xdg_data_home) as (shell_env, bus):
            ui_env = shell_env.copy()
            ui_env["PATH"] = f"{bin_dir}:{ui_env.get('PATH', '')}"
            ui_env["XDG_CURRENT_DESKTOP"] = "GNOME"

            ui_proc = subprocess.Popen([GSR_UI_BIN], env=ui_env)
            try:
                wait_for_dbus_owner(bus, timeout=15.0)
                print("PASS [Phase 2 - Extension enabled & D-Bus active after simulated relog]")

                print("\n=== E2E Manual Test Ready ===")
                print(f"Watching screenshots directory: {SCREENSHOTS_DIR}")
                print("Take as many screenshots in gsr-ui as you want. Close gsr-ui (or press Ctrl+C) to finish.\n")

                last_mtime = time.time()
                verified_count = 0

                try:
                    while ui_proc.poll() is None:
                        found = find_newest_png(SCREENSHOTS_DIR, last_mtime)
                        if found:
                            filepath, mtime = found
                            last_mtime = mtime

                            prev_size = -1
                            while True:
                                curr_size = os.stat(filepath).st_size
                                if curr_size > 0 and curr_size == prev_size:
                                    break
                                prev_size = curr_size
                                time.sleep(0.03)

                            with open(filepath, "rb") as f:
                                disk_bytes = f.read()

                            wait_for_matching_clipboard(filepath, disk_bytes)
                            verified_count += 1
                            print(f"[PASS #{verified_count}] {os.path.basename(filepath)} "
                                  f"({len(disk_bytes)} bytes) matched Wayland clipboard SHA256!")
                        time.sleep(0.1)
                except KeyboardInterrupt:
                    pass
            finally:
                stop_gsr_ui(ui_proc)

            time.sleep(0.1)
            ps = subprocess.run(["pgrep", "-f", ROOT_TEST_BIN], capture_output=True)
            assert ps.returncode != 0, "Helper process survived after gsr-ui exited!"
            print(f"\nVerified {verified_count} screenshot(s) end-to-end and confirmed helper exited cleanly!")
    finally:
        shutil.rmtree(bin_dir, ignore_errors=True)
        shutil.rmtree(sandbox_root, ignore_errors=True)
        if os.path.exists(ROOT_TEST_BIN):
            subprocess.run(["sudo", "rm", "-f", ROOT_TEST_BIN], check=False)


if __name__ == "__main__":
    main()
