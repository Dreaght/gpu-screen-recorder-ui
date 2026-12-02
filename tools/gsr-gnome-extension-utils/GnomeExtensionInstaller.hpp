#pragma once

#include <dbus/dbus.h>
#include <string>

struct GnomeExtensionInstallConfig {
    std::string extension_uuid;
    std::string native_source_dir;
    std::string flatpak_source_dir;
    std::string log_prefix;
};

bool ensure_gnome_extension_installed_and_enabled(DBusConnection *connection,
                                                  const GnomeExtensionInstallConfig &config);
