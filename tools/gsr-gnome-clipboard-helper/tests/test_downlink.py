#!/usr/bin/env python3
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

HELPER_BUILD_BIN = "buildDir/gsr-gnome-clipboard-helper"
ROOT_TEST_BIN = "/tmp/gsr-gnome-clipboard-helper-test-root"
EXTENSION_UUID = "fd-clipboard@test"
DBUS_DEST = "com.dec05eba.gpu_screen_recorder.Clipboard"
SAMPLE_PNG = "/usr/share/pixmaps/fedora-logo-small.png"


def get_open_fds(pid: int) -> list[int]:
    return sorted(int(fd) for fd in os.listdir(f"/proc/{pid}/fd"))


def prepare_root_owned_helper() -> str:
    """Copies the compiled helper to /tmp and sets root:root ownership required by extension.js."""
    shutil.copy2(HELPER_BUILD_BIN, ROOT_TEST_BIN)
    os.chmod(ROOT_TEST_BIN, 0o755)
    st = os.stat(ROOT_TEST_BIN)
    if st.st_uid != 0:
        subprocess.run(["sudo", "chown", "root:root", ROOT_TEST_BIN], check=True)
    return ROOT_TEST_BIN


@contextmanager
def isolated_gnome_shell(allow_exe: str):
    """Starts an isolated gnome-shell --devkit --wayland session (extension starts disabled)."""
    xdg_config_home = tempfile.mkdtemp(prefix="gsr-downlink-test-")
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = xdg_config_home
    env["GSR_CLIPBOARD_TEST_ALLOW_EXE"] = allow_exe

    shell_proc = subprocess.Popen(
        ["gnome-shell", "--devkit", "--wayland"],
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
            raise TimeoutError("Timed out waiting for gnome-shell D-Bus interface")

        yield bus, env
    finally:
        shell_proc.terminate()
        try:
            shell_proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            shell_proc.kill()
            shell_proc.wait()
        shutil.rmtree(xdg_config_home, ignore_errors=True)


def wait_for_dbus_owner(bus: Gio.DBusConnection, present: bool, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            res = bus.call_sync(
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
            if present and res:
                return
        except GLib.Error:
            if not present:
                return
        time.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for {DBUS_DEST} owner present={present}")


def main():
    if os.environ.get("GSR_IN_DBUS_SESSION") != "1":
        env = os.environ.copy()
        env.update({"GSR_IN_DBUS_SESSION": "1"})
        os.execvpe("dbus-run-session", ["dbus-run-session", sys.executable, os.path.abspath(__file__)], env)

    with open(SAMPLE_PNG, "rb") as f:
        expected_png_bytes = f.read()

    helper_bin = prepare_root_owned_helper()

    try:
        with isolated_gnome_shell(allow_exe=helper_bin) as (bus, shell_env):
            # Ensure extension starts disabled
            subprocess.run(
                ["gnome-extensions", "disable", EXTENSION_UUID],
                env=shell_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            wait_for_dbus_owner(bus, present=False)

            # Start C++ helper while extension is disabled
            helper_proc = subprocess.Popen(
                [helper_bin],
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                time.sleep(0.1)
                assert helper_proc.poll() is None, "Helper exited prematurely"
                baseline_fds = get_open_fds(helper_proc.pid)

                # Test 1: Queue FD while extension is disabled (must hold 1 cached FD)
                helper_proc.send_signal(signal.SIGUSR1)
                time.sleep(0.1)
                assert len(get_open_fds(helper_proc.pid)) == len(baseline_fds) + 1, (
                    "Expected 1 cached FD while extension disabled"
                )
                print("PASS [Test 1 - Cached FD while extension disabled]")

                # Test 2: Enable extension mid-session -> helper must flush cached FD automatically
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    subprocess.run(
                        ["gnome-extensions", "enable", EXTENSION_UUID],
                        env=shell_env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    try:
                        wait_for_dbus_owner(bus, present=True, timeout=0.5)
                        break
                    except TimeoutError:
                        pass
                else:
                    raise TimeoutError("Failed to enable extension")

                time.sleep(0.15)
                assert get_open_fds(helper_proc.pid) == baseline_fds, (
                    "Cached FD was not flushed and closed after enabling extension"
                )
                print("PASS [Test 2 - Cached FD flushed upon extension enable]")

                # Test 3: Live FD delivery while extension is active
                helper_proc.send_signal(signal.SIGUSR1)
                time.sleep(0.15)
                assert get_open_fds(helper_proc.pid) == baseline_fds, (
                    "FD leak after live delivery"
                )
                print(f"PASS [Test 3 - Live FD delivered ({len(expected_png_bytes)} bytes) with zero leaks]")

                # Test 4: Disable extension again -> helper handles NameOwnerChanged without crashing
                subprocess.run(["gnome-extensions", "disable", EXTENSION_UUID], env=shell_env, check=True)
                wait_for_dbus_owner(bus, present=False)
                assert helper_proc.poll() is None, "Helper crashed when extension was disabled"
                print("PASS [Test 4 - Handled extension disable gracefully]")

            finally:
                helper_proc.terminate()
                _, stderr_out = helper_proc.communicate(timeout=2.0)

                assert "Error:" not in stderr_out, f"Helper logged an error:\n{stderr_out}"
                assert stderr_out.count("SetImageFromFD succeeded (4680 bytes)") == 2

                if stderr_out:
                    print("\n--- Helper stderr ---")
                    print(stderr_out.strip())
    finally:
        if os.path.exists(ROOT_TEST_BIN):
            subprocess.run(["sudo", "rm", "-f", ROOT_TEST_BIN], check=False)

    print("\nAll downlink integration tests passed!")


if __name__ == "__main__":
    main()
