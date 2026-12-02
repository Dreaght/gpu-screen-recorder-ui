#pragma once

#include "DownlinkSink.hpp"
#include "../../gsr-gnome-extension-utils/GnomeExtensionInstaller.hpp"
#include <dbus/dbus.h>
#include <optional>
#include <string>

struct DbusClipboardConfig {
    std::string destination = "com.dec05eba.gpu_screen_recorder.Clipboard";
    std::string object_path = "/com/dec05eba/gpu_screen_recorder/Clipboard";
    std::string interface_name = "com.dec05eba.gpu_screen_recorder.Clipboard";
    std::string method_name = "SetImageFromFD";
    std::optional<GnomeExtensionInstallConfig> extension_install;
};

class GnomeClipboardDbus : public DownlinkSink {
public:
    explicit GnomeClipboardDbus(DbusClipboardConfig config = {});
    ~GnomeClipboardDbus() override;

    int poll_fd() const override { return watch_fd_; }
    void process_events() override;
    bool is_ready() const override { return connected_ && has_owner_; }
    void send_fd(UniqueFd fd) override;
    void send_clear() override {}

private:
    bool init_sandbox();
    bool init_dbus();
    void query_initial_owner();
    void handle_name_owner_changed(DBusMessage *msg);

    static dbus_bool_t on_add_watch(DBusWatch *watch, void *data);
    static void on_remove_watch(DBusWatch *watch, void *data);
    static void on_watch_toggled(DBusWatch *watch, void *data);

    DbusClipboardConfig config_;
    DBusConnection *conn_ = nullptr;
    int watch_fd_ = -1;
    bool connected_ = false;
    bool has_owner_ = false;
};
