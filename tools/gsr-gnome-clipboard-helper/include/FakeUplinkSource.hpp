#pragma once

#include "UplinkSource.hpp"
#include <sys/eventfd.h>
#include <fcntl.h>
#include <signal.h>
#include <unistd.h>
#include <string>

class FakeUplinkSource : public UplinkSource {
public:
    explicit FakeUplinkSource(const std::string &sample_path)
        : sample_fd_(open(sample_path.c_str(), O_RDONLY | O_CLOEXEC)),
          notify_fd_(eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC)) {
        instance_ = this;
        signal(SIGUSR1, &FakeUplinkSource::on_sigusr1);
    }

    ~FakeUplinkSource() override {
        if (sample_fd_ >= 0) close(sample_fd_);
        if (notify_fd_ >= 0) close(notify_fd_);
    }

    int poll_fd() const override { return notify_fd_; }

    UplinkEvent poll_next() override {
        uint64_t val = 0;
        if (read(notify_fd_, &val, sizeof(val)) <= 0) {
            return { UplinkEventType::Empty, {} };
        }
        if (sample_fd_ < 0)
            return { UplinkEventType::Error, {} };

        lseek(sample_fd_, 0, SEEK_SET);
        int dup_fd = fcntl(sample_fd_, F_DUPFD_CLOEXEC, 0);
        if (dup_fd < 0)
            return { UplinkEventType::Error, {} };

        return { UplinkEventType::SetFd, UniqueFd(dup_fd) };
    }

private:
    static void on_sigusr1(int) {
        if (instance_ && instance_->notify_fd_ >= 0) {
            uint64_t one = 1;
            ssize_t ignored = write(instance_->notify_fd_, &one, sizeof(one));
            (void)ignored;
        }
    }

    int sample_fd_ = -1;
    int notify_fd_ = -1;
    static inline FakeUplinkSource *instance_ = nullptr;
};
