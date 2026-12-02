#include <dbus/dbus.h>
#include <iostream>
#include <fstream>
#include <sstream>
#include <string>

#include "tools/gsr-gnome-extension-utils/GnomeExtensionInstaller.hpp"

static const char *EXTENSION_UUID = "gpu-screen-recorder@dec05eba.com";

static const char *INTROSPECTION_XML =
    "<!DOCTYPE node PUBLIC \"-//freedesktop//DTD D-BUS Object Introspection 1.0//EN\"\n"
    "\"http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd\">\n"
    "<node>\n"
    "  <interface name='com.dec05eba.gpu_screen_recorder'>\n"
    "    <method name='updateActiveWindow'>\n"
    "      <arg type='s' name='title' direction='in'/>\n"
    "      <arg type='b' name='fullscreen' direction='in'/>\n"
    "      <arg type='s' name='monitorName' direction='in'/>\n"
    "      <arg type='i' name='pid' direction='in'/>\n"
    "    </method>\n"
    "  </interface>\n"
    "  <interface name='org.freedesktop.DBus.Introspectable'>\n"
    "    <method name='Introspect'>\n"
    "      <arg type='s' name='data' direction='out'/>\n"
    "    </method>\n"
    "  </interface>\n"
    "</node>\n";

class GsrGnomeHelper {
public:
    DBusConnection *connection = nullptr;
    DBusError err;

    std::string active_window_title;
    bool active_window_fullscreen = false;
    std::string active_window_monitor_name;
    int active_window_pid = -1;

    bool init() {
        dbus_error_init(&err);

        connection = dbus_bus_get(DBUS_BUS_SESSION, &err);
        if(dbus_error_is_set(&err)) {
            std::cerr << "Error: gsr-gnome-helper: failed to connect to session bus: " << err.message << "\n";
            dbus_error_free(&err);
            return false;
        }
        if(!connection) {
            std::cerr << "Error: gsr-gnome-helper: connection is null\n";
            return false;
        }

        const int ret = dbus_bus_request_name(connection, "com.dec05eba.gpu_screen_recorder",
                                              DBUS_NAME_FLAG_REPLACE_EXISTING, &err);
        if(dbus_error_is_set(&err)) {
            std::cerr << "Error: gsr-gnome-helper: failed to request name: " << err.message << "\n";
            dbus_error_free(&err);
            return false;
        }
        if(ret != DBUS_REQUEST_NAME_REPLY_PRIMARY_OWNER) {
            std::cerr << "Error: gsr-gnome-helper: not primary owner of the name\n";
            return false;
        }

        std::cerr << "Info: gsr-gnome-helper: DBus server initialized on com.dec05eba.gpu_screen_recorder\n";

        GnomeExtensionInstallConfig install_cfg;
        install_cfg.extension_uuid = EXTENSION_UUID;
        install_cfg.native_source_dir = GNOME_EXTENSION_SOURCE_DIR;
        install_cfg.flatpak_source_dir = "/var/lib/flatpak/app/com.dec05eba.gpu_screen_recorder/current/active/files/share/gsr-ui/gnome-extension";
        install_cfg.log_prefix = "gsr-gnome-helper";
        ensure_gnome_extension_installed_and_enabled(connection, install_cfg);

        return true;
    }

    void run() {
        while(true) {
            dbus_connection_read_write(connection, 100);
            DBusMessage *msg = dbus_connection_pop_message(connection);
            if(!msg)
                continue;

            if(dbus_message_is_method_call(msg, "org.freedesktop.DBus.Introspectable", "Introspect")) {
                handle_introspect(msg);
            } else if(dbus_message_is_method_call(msg, "com.dec05eba.gpu_screen_recorder", "updateActiveWindow")) {
                handle_update_active_window(msg);
            }

            dbus_message_unref(msg);
        }
    }

    void handle_introspect(DBusMessage *msg) {
        DBusMessage *reply = dbus_message_new_method_return(msg);
        if(!reply)
            return;

        DBusMessageIter args;
        dbus_message_iter_init_append(reply, &args);

        if(!dbus_message_iter_append_basic(&args, DBUS_TYPE_STRING, &INTROSPECTION_XML)) {
            dbus_message_unref(reply);
            return;
        }

        dbus_connection_send(connection, reply, nullptr);
        dbus_connection_flush(connection);
        dbus_message_unref(reply);
    }

    void handle_update_active_window(DBusMessage *msg) {
        DBusMessageIter args;
        DBusBasicValue title;
        DBusBasicValue fullscreen;
        DBusBasicValue monitorName;

        if(!dbus_message_iter_init(msg, &args)) {
            send_error_reply(msg, "No arguments provided");
            return;
        }

        if(dbus_message_iter_get_arg_type(&args) != DBUS_TYPE_STRING) {
            send_error_reply(msg, "Expected string argument");
            return;
        }
        dbus_message_iter_get_basic(&args, &title);

        if(!dbus_message_iter_next(&args)) {
            send_error_reply(msg, "Not enough arguments provided");
            return;
        }
        if(dbus_message_iter_get_arg_type(&args) != DBUS_TYPE_BOOLEAN) {
            send_error_reply(msg, "Expected boolean argument");
            return;
        }
        dbus_message_iter_get_basic(&args, &fullscreen);

        if(!dbus_message_iter_next(&args)) {
            send_error_reply(msg, "Not enough arguments provided");
            return;
        }
        if(dbus_message_iter_get_arg_type(&args) != DBUS_TYPE_STRING) {
            send_error_reply(msg, "Expected string argument");
            return;
        }
        dbus_message_iter_get_basic(&args, &monitorName);

        if(title.str) {
            if(active_window_title != title.str) {
                active_window_title = title.str;
                std::cout << "Active window title set to: " << active_window_title << "\n";
                std::cout.flush();
            }
        } else {
            send_error_reply(msg, "Failed to read string");
            return;
        }

        if(active_window_fullscreen != fullscreen.bool_val) {
            active_window_fullscreen = fullscreen.bool_val;
            std::cout << "Active window fullscreen state set to: " << active_window_fullscreen << "\n";
            std::cout.flush();
        }

        if(monitorName.str) {
            if(active_window_monitor_name != monitorName.str) {
                active_window_monitor_name = monitorName.str;
                std::cout << "Active window monitor name set to: " << active_window_monitor_name << "\n";
                std::cout.flush();
            }
        } else {
            send_error_reply(msg, "Failed to read string");
            return;
        }

        int pid = -1;
        if(dbus_message_iter_next(&args) && dbus_message_iter_get_arg_type(&args) == DBUS_TYPE_INT32) {
            DBusBasicValue pid_value;
            dbus_message_iter_get_basic(&args, &pid_value);
            pid = pid_value.i32;
        }

        if(pid <= 0)
            pid = -1;

        if(active_window_pid != pid) {
            active_window_pid = pid;
            std::cout << "Active window pid set to: " << active_window_pid << "\n";
            std::cout.flush();
        }

        send_success_reply(msg);
    }

    void send_success_reply(DBusMessage *msg) {
        DBusMessage *reply = dbus_message_new_method_return(msg);
        if(reply) {
            dbus_connection_send(connection, reply, nullptr);
            dbus_connection_flush(connection);
            dbus_message_unref(reply);
        }
    }

    void send_error_reply(DBusMessage *msg, const char *error_msg) {
        DBusMessage *reply = dbus_message_new_error(msg, "com.dec05eba.gpu_screen_recorder.Error", error_msg);
        if(reply) {
            dbus_connection_send(connection, reply, nullptr);
            dbus_connection_flush(connection);
            dbus_message_unref(reply);
        }
    }

    ~GsrGnomeHelper() {
        if(connection) {
            dbus_bus_release_name(connection, "com.dec05eba.gpu_screen_recorder", nullptr);
            dbus_connection_unref(connection);
        }
    }
};

int main() {
    GsrGnomeHelper helper;
    if(!helper.init())
        return 1;

    helper.run();
    return 0;
}
