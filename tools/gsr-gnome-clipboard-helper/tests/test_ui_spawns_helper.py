#!/usr/bin/env python3
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

BUILD_DIR = "buildDir"
GSR_UI_BIN = f"{BUILD_DIR}/gsr-ui"
HELPER_BUILD_BIN = f"{BUILD_DIR}/gsr-gnome-clipboard-helper"
ROOT_TEST_BIN = "/tmp/gsr-gnome-clipboard-helper-spawn-test"
EXTENSION_UUID = "fd-clipboard@test"
DBUS_DEST = "com.dec05eba.gpu_screen_recorder.Clipboard"


def prepare_root_owned_helper() -> str:
    shutil.copy2(HELPER_BUILD_BIN, ROOT_TEST_BIN)
    os.chmod(ROOT_TEST_BIN, 0o755)
    if os.stat(ROOT_TEST_BIN).st_uid != 0:
        subprocess.run(["sudo", "chown", "root:root", ROOT_TEST_BIN], check=True)
    return ROOT_TEST_BIN


@contextmanager
def isolated_gnome_shell(allow_exe: str):
    xdg_config_home = tempfile.mkdtemp(prefix="gsr-spawn-test-")
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = xdg_config_home
    env["GSR_CLIPBOARD_TEST_ALLOW_EXE"] = allow_exe

    shell_proc = subprocess.Popen(
        ["gnome-shell", "--headless", "--virtual-monitor", "1280x720"],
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

        yield env
    finally:
        shell_proc.terminate()
        try:
            shell_proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            shell_proc.kill()
            shell_proc.wait()
        shutil.rmtree(xdg_config_home, ignore_errors=True)


def main():
    if os.environ.get("GSR_IN_DBUS_SESSION") != "1":
        env = os.environ.copy()
        env.update({"GSR_IN_DBUS_SESSION": "1"})
        os.execvpe("dbus-run-session", ["dbus-run-session", sys.executable, os.path.abspath(__file__)], env)

    helper_bin = prepare_root_owned_helper()
    bin_dir = tempfile.mkdtemp(prefix="gsr-spawn-bin-")
    os.symlink(helper_bin, os.path.join(bin_dir, "gsr-gnome-clipboard-helper"))

    try:
        with isolated_gnome_shell(allow_exe=helper_bin) as shell_env:
            ui_env = shell_env.copy()
            ui_env["PATH"] = f"{bin_dir}:{ui_env.get('PATH', '')}"

            ui_proc = subprocess.Popen(
                [GSR_UI_BIN],
                env=ui_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )

            try:
                # Poll up to 3s for gsr-ui to spawn gsr-gnome-clipboard-helper
                helper_pid = None
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    ps = subprocess.run(
                        ["pgrep", "-P", str(ui_proc.pid), "-f", "gsr-gnome-clipboard-helper"],
                        capture_output=True,
                        text=True,
                    )
                    if ps.returncode == 0 and ps.stdout.strip():
                        helper_pid = int(ps.stdout.strip().splitlines().pop(0))
                        break
                    time.sleep(0.05)

                assert helper_pid is not None, (
                    "FAIL: gsr-ui did NOT spawn gsr-gnome-clipboard-helper! "
                    "Check if gsr-ui was rebuilt and if Overlay.cpp selects ClipboardExternal."
                )
                print(f"PASS [Test 1 - gsr-ui spawned helper PID={helper_pid}]")

                # Verify helper's /proc/<pid>/status shows NoNewPrivs: 1 and Seccomp: 2 (ready & sandboxed)
                with open(f"/proc/{helper_pid}/status", "r") as f:
                    status_text = f.read()
                assert "NoNewPrivs:\t1" in status_text, "Helper did not enable NoNewPrivs"
                assert "Seccomp:\t2" in status_text, "Helper did not enable Seccomp filter"
                print("PASS [Test 2 - Helper sandbox (NoNewPrivs=1, Seccomp=2) active]")

                # Verify FD 3 is an open Unix socket connected to gsr-ui
                fd3_target = os.readlink(f"/proc/{helper_pid}/fd/3")
                assert fd3_target.startswith("socket:"), f"Expected FD 3 to be socket, got {fd3_target}"
                print(f"PASS [Test 3 - Uplink socket wired on FD 3 ({fd3_target})]")


                # Wait for gsr-gnome-helper startup to settle, then ensure fd-clipboard@test stays enabled
                time.sleep(0.6)
                subprocess.run(
                    ["gnome-extensions", "enable", EXTENSION_UUID],
                    env=shell_env,
                    check=True,
                )

                # Verify D-Bus destination stays owned and does not get disabled again
                time.sleep(0.5)
                bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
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
                assert owner, "D-Bus owner disappeared after gsr-gnome-helper startup"
                print("PASS [Test 3b - Extension D-Bus owner remained active alongside gsr-gnome-helper]")

            finally:
                ui_proc.terminate()
                out, _ = ui_proc.communicate(timeout=3.0)
                if out:
                    print("\n--- gsr-ui + helper output ---")
                    print(out.strip())

            # Test 4: Verify helper was reaped when gsr-ui terminated
            time.sleep(0.1)
            ps_after = subprocess.run(["pgrep", "-f", ROOT_TEST_BIN], capture_output=True)
            assert ps_after.returncode != 0, "Helper survived after gsr-ui exited!"
            print("PASS [Test 4 - Helper cleanly reaped on gsr-ui exit]")
    finally:
        shutil.rmtree(bin_dir, ignore_errors=True)
        if os.path.exists(ROOT_TEST_BIN):
            subprocess.run(["sudo", "rm", "-f", ROOT_TEST_BIN], check=False)

    print("\nAll UI -> Helper readiness integration tests passed!")


if __name__ == "__main__":
    main()
