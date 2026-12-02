#include "../include/GnomeClipboardDbus.hpp"
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

GnomeClipboardDbus::GnomeClipboardDbus(DbusClipboardConfig config)
    : config_(std::move(config)) {
    if(!init_dbus()) {
        fprintf(stderr, "Error: GnomeClipboardDbus: failed to connect to session D-Bus\n");
        return;
    }
    if(config_.extension_install.has_value()) {
        ensure_gnome_extension_installed_and_enabled(conn_, *config_.extension_install);
    }
    if(!init_sandbox()) {
        fprintf(stderr, "Error: GnomeClipboardDbus: failed to initialize seccomp sandbox\n");
        return;
    }
    connected_ = true;
    query_initial_owner();
}

GnomeClipboardDbus::~GnomeClipboardDbus() {
    if(conn_) {
        dbus_connection_unref(conn_);
        conn_ = nullptr;
    }
}

bool GnomeClipboardDbus::init_sandbox() {
    if(prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        perror("Error: prctl(PR_SET_NO_NEW_PRIVS)");
        return false;
    }

    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, static_cast<uint32_t>(offsetof(struct seccomp_data, nr))),
#ifdef __NR_open
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_open, 3, 0),
#else
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 0xffffffff, 3, 0),
#endif
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_openat, 2, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_openat2, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (EPERM & SECCOMP_RET_DATA)),
    };

    struct sock_fprog prog = {};
    prog.len = static_cast<unsigned short>(std::size(filter));
    prog.filter = filter;

    if(prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &prog) != 0) {
        perror("Error: prctl(PR_SET_SECCOMP)");
        return false;
    }
    return true;
}

dbus_bool_t GnomeClipboardDbus::on_add_watch(DBusWatch *watch, void *data) {
    auto *self = static_cast<GnomeClipboardDbus *>(data);
    if(dbus_watch_get_enabled(watch) && (dbus_watch_get_flags(watch) & DBUS_WATCH_READABLE)) {
        self->watch_fd_ = dbus_watch_get_unix_fd(watch);
    }
    return TRUE;
}

void GnomeClipboardDbus::on_remove_watch(DBusWatch *watch, void *data) {
    auto *self = static_cast<GnomeClipboardDbus *>(data);
    if(dbus_watch_get_unix_fd(watch) == self->watch_fd_) {
        self->watch_fd_ = -1;
    }
}

void GnomeClipboardDbus::on_watch_toggled(DBusWatch *watch, void *data) {
    auto *self = static_cast<GnomeClipboardDbus *>(data);
    if(dbus_watch_get_enabled(watch) && (dbus_watch_get_flags(watch) & DBUS_WATCH_READABLE)) {
        self->watch_fd_ = dbus_watch_get_unix_fd(watch);
    } else if (dbus_watch_get_unix_fd(watch) == self->watch_fd_) {
        self->watch_fd_ = -1;
    }
}

bool GnomeClipboardDbus::init_dbus() {
    DBusError err;
    dbus_error_init(&err);

    conn_ = dbus_bus_get(DBUS_BUS_SESSION, &err);
    if(dbus_error_is_set(&err) || !conn_) {
        fprintf(stderr, "Error: GnomeClipboardDbus: dbus_bus_get failed: %s\n", err.message ? err.message : "unknown");
        dbus_error_free(&err);
        return false;
    }

    dbus_connection_set_exit_on_disconnect(conn_, FALSE);

    if(!dbus_connection_set_watch_functions(conn_, on_add_watch, on_remove_watch, on_watch_toggled, this, nullptr)) {
        return false;
    }

    const std::string match_rule =
        "type='signal',sender='org.freedesktop.DBus',interface='org.freedesktop.DBus',"
        "member='NameOwnerChanged',arg0='" + config_.destination + "'";

    dbus_bus_add_match(conn_, match_rule.c_str(), &err);
    if(dbus_error_is_set(&err)) {
        fprintf(stderr, "Error: GnomeClipboardDbus: dbus_bus_add_match failed: %s\n", err.message);
        dbus_error_free(&err);
        return false;
    }
    dbus_connection_flush(conn_);
    return true;
}

void GnomeClipboardDbus::query_initial_owner() {
    DBusError err;
    dbus_error_init(&err);
    has_owner_ = dbus_bus_name_has_owner(conn_, config_.destination.c_str(), &err) == TRUE;
    if(dbus_error_is_set(&err)) {
        dbus_error_free(&err);
        has_owner_ = false;
    }
    fprintf(stderr, "Info: GnomeClipboardDbus: initial owner present = %s\n", has_owner_ ? "true" : "false");
}

void GnomeClipboardDbus::handle_name_owner_changed(DBusMessage *msg) {
    const char *name = nullptr;
    const char *old_owner = nullptr;
    const char *new_owner = nullptr;
    if(dbus_message_get_args(msg, nullptr,
                              DBUS_TYPE_STRING, &name,
                              DBUS_TYPE_STRING, &old_owner,
                              DBUS_TYPE_STRING, &new_owner,
                              DBUS_TYPE_INVALID)) {
        if(name && config_.destination == name) {
            has_owner_ = (new_owner && *new_owner != '\0');
            fprintf(stderr, "Info: GnomeClipboardDbus: NameOwnerChanged -> ready=%s\n", has_owner_ ? "true" : "false");
        }
    }
}

void GnomeClipboardDbus::process_events() {
    if(!conn_)
        return;

    dbus_connection_read_write(conn_, 0);

    while(DBusMessage *msg = dbus_connection_pop_message(conn_)) {
        if(dbus_message_is_signal(msg, "org.freedesktop.DBus", "NameOwnerChanged")) {
            handle_name_owner_changed(msg);
        }
        dbus_message_unref(msg);
    }

    if(dbus_connection_get_is_connected(conn_) == FALSE) {
        connected_ = false;
        has_owner_ = false;
    }
}

void GnomeClipboardDbus::send_fd(UniqueFd fd) {
    if(!is_ready() || !fd)
        return;

    DBusMessage *msg = dbus_message_new_method_call(
        config_.destination.c_str(),
        config_.object_path.c_str(),
        config_.interface_name.c_str(),
        config_.method_name.c_str());

    if(!msg)
        return;

    int raw_fd = fd.get();
    dbus_message_append_args(msg, DBUS_TYPE_UNIX_FD, &raw_fd, DBUS_TYPE_INVALID);

    DBusError err;
    dbus_error_init(&err);

    DBusMessage *reply = dbus_connection_send_with_reply_and_block(conn_, msg, 2000, &err);
    dbus_message_unref(msg);

    if(dbus_error_is_set(&err) || !reply) {
        fprintf(stderr, "Error: GnomeClipboardDbus: %s failed: %s\n",
                config_.method_name.c_str(), err.message ? err.message : "no reply");
        dbus_error_free(&err);
        if(reply)
            dbus_message_unref(reply);
        return;
    }

    uint32_t bytes_written = 0;
    if(dbus_message_get_args(reply, nullptr, DBUS_TYPE_UINT32, &bytes_written, DBUS_TYPE_INVALID)) {
        fprintf(stderr, "Info: GnomeClipboardDbus: SetImageFromFD succeeded (%u bytes)\n", bytes_written);
    }
    dbus_message_unref(reply);
}
