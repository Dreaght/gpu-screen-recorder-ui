#include "GnomeExtensionInstaller.hpp"
#include <unistd.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <iostream>
#include <fstream>
#include <sstream>

static std::string read_file(const std::string &path) {
    std::ifstream f(path, std::ios::binary);
    if(!f)
        return {};
    std::ostringstream ss;
    ss << f.rdbuf();
    return ss.str();
}

static bool write_file(const std::string &path, const std::string &contents) {
    std::ofstream f(path, std::ios::binary | std::ios::trunc);
    if(!f)
        return false;
    f.write(contents.data(), contents.size());
    return f.good();
}

static int mkdir_p(const std::string &path, const std::string &log_prefix) {
    if(path.empty())
        return -1;
    size_t pos = 0;
    while (true) {
        pos = path.find('/', pos + 1);
        const std::string sub = (pos == std::string::npos) ? path : path.substr(0, pos);
        if(!sub.empty() && sub != "/") {
            if(mkdir(sub.c_str(), 0755) != 0 && errno != EEXIST) {
                std::cerr << "Error: " << log_prefix << ": mkdir " << sub << ": " << strerror(errno) << '\n';
                return -1;
            }
        }
        if(pos == std::string::npos)
            break;
    }
    return 0;
}

static std::string get_extension_install_dir(const std::string &extension_uuid) {
    const char *xdg = getenv("XDG_DATA_HOME");
    if(xdg && xdg[0])
        return std::string(xdg) + "/gnome-shell/extensions/" + extension_uuid;

    const char *home = getenv("HOME");
    if(home && home[0])
        return std::string(home) + "/.local/share/gnome-shell/extensions/" + extension_uuid;

    return {};
}

static bool install_extension(const std::string &source_dir, const std::string &target_dir, const std::string &log_prefix) {
    if(target_dir.empty()) {
        std::cerr << "Error: " << log_prefix << ": cannot determine extension install directory (no $HOME)\n";
        return false;
    }
    if(mkdir_p(target_dir, log_prefix) != 0)
        return false;

    auto copy_one = [&](const char *name) {
        const std::string src = source_dir + "/" + name;
        const std::string dst = target_dir + "/" + name;
        const std::string contents = read_file(src);
        if(contents.empty()) {
            std::cerr << "Error: " << log_prefix << ": failed to read " << src << '\n';
            return false;
        }
        if(!write_file(dst, contents)) {
            std::cerr << "Error: " << log_prefix << ": failed to write " << dst << '\n';
            return false;
        }
        return true;
    };

    if(!copy_one("metadata.json"))
        return false;
    if(!copy_one("extension.js"))
        return false;

    std::cerr << "Info: " << log_prefix << ": installed gnome shell extension to " << target_dir << '\n';
    return true;
}

static bool install_extension_via_host(const std::string &source_dir, const std::string &extension_uuid, const std::string &log_prefix) {
    const std::string cmd =
        "set -e; "
        "target=\"${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/" + extension_uuid + "\"; "
        "mkdir -p \"$target\" && "
        "cp -f \"" + source_dir + "/metadata.json\" \"$target/metadata.json\" && "
        "cp -f \"" + source_dir + "/extension.js\" \"$target/extension.js\"";

    pid_t pid = fork();
    if(pid == -1) {
        perror(("Error: " + log_prefix + ": fork").c_str());
        return false;
    }
    if(pid == 0) {
        const char *args[] = { "flatpak-spawn", "--host", "--", "/bin/sh", "-c", cmd.c_str(), nullptr };
        execvp(args[0], (char* const*)args);
        _exit(127);
    }

    int status = 0;
    while(waitpid(pid, &status, 0) == -1) {
        if(errno != EINTR)
            return false;
    }
    if(!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        std::cerr << "Error: " << log_prefix << ": host install failed (exit "
                  << (WIFEXITED(status) ? WEXITSTATUS(status) : -1) << ")\n";
        return false;
    }
    std::cerr << "Info: " << log_prefix << ": installed gnome shell extension on host\n";
    return true;
}

static bool reload_extension(DBusConnection *connection, const std::string &extension_uuid) {
    DBusMessage *msg = dbus_message_new_method_call(
        "org.gnome.Shell.Extensions",
        "/org/gnome/Shell/Extensions",
        "org.gnome.Shell.Extensions",
        "ReloadExtension");
    if(!msg)
        return false;

    const char *uuid = extension_uuid.c_str();
    dbus_message_append_args(msg, DBUS_TYPE_STRING, &uuid, DBUS_TYPE_INVALID);

    DBusError local_err;
    dbus_error_init(&local_err);
    DBusMessage *reply = dbus_connection_send_with_reply_and_block(connection, msg, 3000, &local_err);
    dbus_message_unref(msg);

    if(dbus_error_is_set(&local_err)) {
        // Older shells may not implement ReloadExtension — that's fine.
        dbus_error_free(&local_err);
    }
    if(reply) {
        dbus_message_unref(reply);
        return true;
    }
    return false;
}

static bool enable_extension(DBusConnection *connection, const std::string &extension_uuid, const std::string &log_prefix) {
    DBusMessage *msg = dbus_message_new_method_call(
        "org.gnome.Shell.Extensions",
        "/org/gnome/Shell/Extensions",
        "org.gnome.Shell.Extensions",
        "EnableExtension");
    if(!msg)
        return false;

    const char *uuid = extension_uuid.c_str();
    dbus_message_append_args(msg, DBUS_TYPE_STRING, &uuid, DBUS_TYPE_INVALID);

    DBusError local_err;
    dbus_error_init(&local_err);
    DBusMessage *reply = dbus_connection_send_with_reply_and_block(connection, msg, 3000, &local_err);
    dbus_message_unref(msg);

    bool result = false;
    if(dbus_error_is_set(&local_err)) {
        std::cerr << "Error: " << log_prefix << ": EnableExtension: " << local_err.message << '\n';
        dbus_error_free(&local_err);
    } else if(reply) {
        DBusMessageIter args;
        if(dbus_message_iter_init(reply, &args) && dbus_message_iter_get_arg_type(&args) == DBUS_TYPE_BOOLEAN) {
            DBusBasicValue v;
            dbus_message_iter_get_basic(&args, &v);
            result = v.bool_val;
        } else {
            result = true;
        }
    }
    if(reply)
        dbus_message_unref(reply);

    if(result) {
        std::cerr << "Info: " << log_prefix << ": gnome shell extension enabled\n";
    }
    return result;
}

bool ensure_gnome_extension_installed_and_enabled(DBusConnection *connection,
                                                  const GnomeExtensionInstallConfig &config) {
    const bool inside_flatpak = access("/app/manifest.json", F_OK) == 0;
    const std::string &source_dir = inside_flatpak ? config.flatpak_source_dir : config.native_source_dir;

    const bool installed = inside_flatpak
        ? install_extension_via_host(source_dir, config.extension_uuid, config.log_prefix)
        : install_extension(source_dir, get_extension_install_dir(config.extension_uuid), config.log_prefix);

    if(!installed) {
        std::cerr << "Warning: " << config.log_prefix << ": extension install failed\n";
    }

    // Reload so an upgraded metadata.json / extension.js takes effect without
    // requiring the user to log out. ReloadExtension is a no-op if not yet loaded.
    reload_extension(connection, config.extension_uuid);

    if(!enable_extension(connection, config.extension_uuid, config.log_prefix)) {
        // gnome-shell only scans ~/.local/share/gnome-shell/extensions at session
        // startup, and exposes no DBus rescan, so a fresh install isn't visible
        // until the next login.
        std::cerr << "Warning: " << config.log_prefix << ": failed to enable gnome shell extension; "
                  << "log out and back in once to activate it\n";
        return false;
    }
    return true;
}
