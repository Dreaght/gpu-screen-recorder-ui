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

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

BUILD_DIR = "buildDir"
GSR_UI_BIN = f"{BUILD_DIR}/gsr-ui"
HELPER_BUILD_BIN = f"{BUILD_DIR}/gsr-gnome-clipboard-helper"
ROOT_TEST_BIN = "/tmp/gsr-gnome-clipboard-helper-e2e-root"
EXTENSION_UUID = "fd-clipboard@test"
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

def wait_for_matching_clipboard(env: dict[str, str], filepath: str, expected_bytes: bytes, timeout: float = 5.0) -> bytes:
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
        raise AssertionError(
            f"Timed out waiting for {mime} on GTK4 clipboard (WAYLAND_DISPLAY={env.get('WAYLAND_DISPLAY')}) after saving {filepath}"
        )
    raise AssertionError(
        f"SHA256 mismatch for {filepath} ({mime}): disk={len(expected_bytes)}B vs clip={len(last_clip)}B"
    )


@contextmanager
def isolated_gnome_shell(allow_exe: str):
    xdg_config_home = tempfile.mkdtemp(prefix="gsr-e2e-test-")

    config_dir = os.path.join(xdg_config_home, "gpu-screen-recorder")
    os.makedirs(config_dir, exist_ok=True)
    real_config = os.path.expanduser("~/.config/gpu-screen-recorder/config_ui")
    if os.path.exists(real_config):
        shutil.copy2(real_config, os.path.join(config_dir, "config_ui"))
    else:
        with open(os.path.join(config_dir, "config_ui"), "w") as f:
            f.write('{"screenshot": {"save_screenshot_to_clipboard": true, "save_screenshot_to_disk": true}}')

    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    existing_sockets = {
        name for name in os.listdir(runtime_dir)
        if name.startswith("wayland-") and not name.endswith(".lock")
    }

    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = xdg_config_home
    env["GSR_CLIPBOARD_TEST_ALLOW_EXE"] = allow_exe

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
            subprocess.run(
                ["gnome-extensions", "enable", EXTENSION_UUID],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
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
                    break
            except GLib.Error:
                time.sleep(0.1)
        else:
            raise TimeoutError(f"Timed out waiting for D-Bus name {DBUS_DEST}")

        # Detect the nested devkit compositor socket for wl-paste
        new_sockets = {
                          name for name in os.listdir(runtime_dir)
                          if name.startswith("wayland-") and not name.endswith(".lock")
                      } - existing_sockets
        devkit_wayland = sorted(new_sockets).pop() if new_sockets else env.get("WAYLAND_DISPLAY", "")

        yield env, devkit_wayland

    finally:
        shell_proc.terminate()
        try:
            shell_proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            shell_proc.kill()
            shell_proc.wait()
        shutil.rmtree(xdg_config_home, ignore_errors=True)

        subprocess.run(["pkill", "-9", "-x", "gsr-ui"], capture_output=True)


def main():
    subprocess.run(["pkill", "-9", "-x", "gsr-ui"], capture_output=True)

    if os.environ.get("GSR_IN_DBUS_SESSION") != "1":
        env = os.environ.copy()
        env.update({"GSR_IN_DBUS_SESSION": "1"})
        os.execvpe("dbus-run-session", ["dbus-run-session", sys.executable, os.path.abspath(__file__)], env)

    helper_bin = prepare_root_owned_helper()

    # Put a symlink named 'gsr-gnome-clipboard-helper' in a temp PATH dir pointing to ROOT_TEST_BIN
    bin_dir = tempfile.mkdtemp(prefix="gsr-e2e-bin-")
    os.symlink(helper_bin, os.path.join(bin_dir, "gsr-gnome-clipboard-helper"))

    try:
        with isolated_gnome_shell(allow_exe=helper_bin) as (shell_env, devkit_wayland):
            ui_env = shell_env.copy()
            ui_env["PATH"] = f"{bin_dir}:{ui_env.get('PATH', '')}"
            ui_env["XDG_CURRENT_DESKTOP"] = "GNOME"

            clip_env = shell_env.copy()
            clip_env["WAYLAND_DISPLAY"] = devkit_wayland
            clip_env.pop("DISPLAY", None)

            print("\n=== E2E Manual Test Ready ===")
            print(f"Watching screenshots directory: {SCREENSHOTS_DIR}")
            print("Take as many screenshots in gsr-ui as you want. Close gsr-ui (or press Ctrl+C) to finish.\n")

            ui_proc = subprocess.Popen([GSR_UI_BIN], env=ui_env)

            deadline = time.monotonic() + 15.0
            helper_spawned = False
            while time.monotonic() < deadline:
                assert ui_proc.poll() is None, f"gsr-ui exited early with code {ui_proc.returncode}"
                ps = subprocess.run(["pgrep", "-P", str(ui_proc.pid), "-f", "gsr-gnome-clipboard-helper"], capture_output=True)
                if ps.returncode == 0:
                    helper_spawned = True
                    break
                time.sleep(0.05)

            assert helper_spawned, "Pre-flight failed: gsr-ui did not spawn gsr-gnome-clipboard-helper within 15s"

            time.sleep(0.2)
            subprocess.run(["gnome-extensions", "enable", EXTENSION_UUID], env=shell_env, check=True)

            last_mtime = time.time()
            verified_count = 0

            try:
                while ui_proc.poll() is None:
                    found = find_newest_png(SCREENSHOTS_DIR, last_mtime)
                    if found:
                        filepath, mtime = found
                        last_mtime = mtime

                        # Wait until disk file finishes writing (size stabilizes)
                        prev_size = -1
                        while True:
                            curr_size = os.stat(filepath).st_size
                            if curr_size > 0 and curr_size == prev_size:
                                break
                            prev_size = curr_size
                            time.sleep(0.03)

                        with open(filepath, "rb") as f:
                            disk_bytes = f.read()

                        wait_for_matching_clipboard(clip_env, filepath, disk_bytes)
                        verified_count += 1
                        print(f"[PASS #{verified_count}] {os.path.basename(filepath)} "
                              f"({len(disk_bytes)} bytes) matched Wayland clipboard SHA256!")
                    time.sleep(0.1)
            except KeyboardInterrupt:
                ui_proc.terminate()
                ui_proc.wait()

            # Verify helper was reaped cleanly when gsr-ui exited
            time.sleep(0.1)
            ps = subprocess.run(["pgrep", "-f", ROOT_TEST_BIN], capture_output=True)
            assert ps.returncode != 0, "Helper process survived after gsr-ui exited!"
            print(f"\nVerified {verified_count} screenshot(s) end-to-end and confirmed helper exited cleanly!")
    finally:
        shutil.rmtree(bin_dir, ignore_errors=True)
        if os.path.exists(ROOT_TEST_BIN):
            subprocess.run(["sudo", "rm", "-f", ROOT_TEST_BIN], check=False)


if __name__ == "__main__":
    main()
