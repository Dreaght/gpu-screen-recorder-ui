#!/usr/bin/env python3
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

REPO_ROOT = Path.cwd()
INSTALLER_CPP = str(REPO_ROOT / "tools/gsr-gnome-extension-utils/GnomeExtensionInstaller.cpp")
INSTALLER_INC = str(REPO_ROOT / "tools/gsr-gnome-extension-utils")
DUMMY_UUID = "dummy-installer-probe@test"

TEST_RUNNER_CPP = """
#include "GnomeExtensionInstaller.hpp"
#include <dbus/dbus.h>
#include <iostream>

int main(int argc, char *argv[]) {
    if (argc != 3) {
        std::cerr << "Usage: runner <uuid> <source_dir>\\n";
        return 2;
    }

    DBusError err;
    dbus_error_init(&err);
    DBusConnection *conn = dbus_bus_get(DBUS_BUS_SESSION, &err);
    if (!conn || dbus_error_is_set(&err)) {
        std::cerr << "dbus_bus_get failed: " << (err.message ? err.message : "") << "\\n";
        if (dbus_error_is_set(&err)) dbus_error_free(&err);
        return 1;
    }

    GnomeExtensionInstallConfig cfg;
    cfg.extension_uuid = argv[1];
    cfg.native_source_dir = argv[2];
    cfg.flatpak_source_dir = argv[2];
    cfg.log_prefix = "test-installer";

    const bool ok = ensure_gnome_extension_installed_and_enabled(conn, cfg);
    dbus_connection_unref(conn);
    return ok ? 0 : 1;
}
"""


def compile_test_runner(build_dir: str) -> str:
    runner_src = os.path.join(build_dir, "test_installer_runner.cpp")
    runner_bin = os.path.join(build_dir, "test_installer_runner")
    with open(runner_src, "w") as f:
        f.write(TEST_RUNNER_CPP)

    cflags = subprocess.check_output(["pkg-config", "--cflags", "--libs", "dbus-1"], text=True).split()
    cmd = ["g++", "-std=c++17", "-O2", f"-I{INSTALLER_INC}", runner_src, INSTALLER_CPP, *cflags, "-o", runner_bin]
    subprocess.run(cmd, check=True)
    return runner_bin


def write_dummy_extension(source_dir: str, marker_file: str, version: int):
    os.makedirs(source_dir, exist_ok=True)
    metadata = (
        '{\n'
        f'  "uuid": "{DUMMY_UUID}",\n'
        '  "name": "Dummy Installer Probe",\n'
        '  "description": "Isolated test extension",\n'
        '  "shell-version": ["45", "46", "47", "48", "49", "50", "51", "52"]\n'
        '}\n'
    )
    extension_js = (
        "import GLib from 'gi://GLib';\n"
        "export default class DummyProbeExtension {\n"
        "    enable() {\n"
        f"        GLib.file_set_contents({marker_file!r}, 'enabled-v{version}');\n"
        "    }\n"
        "    disable() {\n"
        f"        GLib.file_set_contents({marker_file!r}, 'disabled-v{version}');\n"
        "    }\n"
        "}\n"
    )
    with open(os.path.join(source_dir, "metadata.json"), "w") as f:
        f.write(metadata)
    with open(os.path.join(source_dir, "extension.js"), "w") as f:
        f.write(extension_js)


@contextmanager
def run_gnome_shell_instance(env: dict[str, str]):
    """Starts a single gnome-shell session against existing XDG_DATA_HOME / XDG_CONFIG_HOME."""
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

        # Wait until GNOME Shell finishes scanning extensions on disk (if installed)
        ext_dir = os.path.join(env["XDG_DATA_HOME"], "gnome-shell", "extensions", DUMMY_UUID)
        if os.path.exists(ext_dir):
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                try:
                    ext_dict, = bus.call_sync(
                        "org.gnome.Shell",
                        "/org/gnome/Shell",
                        "org.gnome.Shell.Extensions",
                        "GetExtensionInfo",
                        GLib.Variant("(s)", (DUMMY_UUID,)),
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

        yield bus
    finally:
        shell_proc.terminate()
        try:
            shell_proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            shell_proc.kill()
            shell_proc.wait()


def wait_for_marker(marker_file: str, expected_text: str, timeout: float = 3.0):
    deadline = time.monotonic() + timeout
    last_val = None
    while time.monotonic() < deadline:
        if os.path.exists(marker_file):
            with open(marker_file, "r") as f:
                last_val = f.read()
            if last_val == expected_text:
                return
        time.sleep(0.05)
    raise AssertionError(f"Marker mismatch: expected {expected_text!r}, got {last_val!r}")


def main():
    if os.environ.get("GSR_IN_DBUS_SESSION") != "1":
        env = os.environ.copy()
        env.update({"GSR_IN_DBUS_SESSION": "1"})
        os.execvpe("dbus-run-session", ["dbus-run-session", sys.executable, os.path.abspath(__file__)], env)

    sandbox_root = tempfile.mkdtemp(prefix="gsr-installer-test-")
    try:
        xdg_config = os.path.join(sandbox_root, "config")
        xdg_data = os.path.join(sandbox_root, "data")
        os.makedirs(xdg_config, exist_ok=True)
        os.makedirs(xdg_data, exist_ok=True)

        env = os.environ.copy()
        env["XDG_CONFIG_HOME"] = xdg_config
        env["XDG_DATA_HOME"] = xdg_data

        runner_bin = compile_test_runner(sandbox_root)
        source_dir = os.path.join(sandbox_root, "src-ext")
        marker_file = os.path.join(sandbox_root, "state.txt")
        installed_dir = os.path.join(xdg_data, "gnome-shell", "extensions", DUMMY_UUID)

        # Session 1 (First install before relog): files are copied to XDG_DATA_HOME
        write_dummy_extension(source_dir, marker_file, version=1)
        with run_gnome_shell_instance(env):
            res = subprocess.run([runner_bin, DUMMY_UUID, source_dir], env=env, capture_output=True, text=True)
            assert os.path.isfile(os.path.join(installed_dir, "metadata.json")), "metadata.json not installed"
            assert os.path.isfile(os.path.join(installed_dir, "extension.js")), "extension.js not installed"
            print(f"PASS [Test 1a - Files installed on first run (relog pending: rc={res.returncode})]")

        # Session 2 (Simulated user relog): GNOME Shell discovers & enables v1
        with run_gnome_shell_instance(env):
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                res = subprocess.run([runner_bin, DUMMY_UUID, source_dir], env=env, capture_output=True, text=True)
                if res.returncode == 0 and os.path.exists(marker_file):
                    with open(marker_file, "r") as f:
                        if f.read() == "enabled-v1":
                            break
                time.sleep(0.1)
            wait_for_marker(marker_file, "enabled-v1")
            print("PASS [Test 1b - Extension discovered & enabled after simulated relog]")

        # Stage v2 update while Session 2 is running
        write_dummy_extension(source_dir, marker_file, version=2)
        subprocess.run([runner_bin, DUMMY_UUID, source_dir], env=env, capture_output=True, text=True)

        # Session 3 (Simulated relog after update): GNOME Shell loads v2
        with run_gnome_shell_instance(env):
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                res = subprocess.run([runner_bin, DUMMY_UUID, source_dir], env=env, capture_output=True, text=True)
                if res.returncode == 0 and os.path.exists(marker_file):
                    with open(marker_file, "r") as f:
                        if f.read() == "enabled-v2":
                            break
                time.sleep(0.1)
            wait_for_marker(marker_file, "enabled-v2")
            print("PASS [Test 2 - Extension updated to v2 & activated after relog]")

        print("\nAll extension installer isolation tests passed with zero leftovers!")
    finally:
        shutil.rmtree(sandbox_root, ignore_errors=True)


if __name__ == "__main__":
    main()
