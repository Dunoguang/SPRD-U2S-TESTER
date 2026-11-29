/* Read-only smoke test and writable Arch root shell for the diagnostic /init. */
#define _GNU_SOURCE

#include <ctype.h>
#include <dirent.h>
#include <elf.h>
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <limits.h>
#include <linux/fs.h>
#include <sched.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/sysmacros.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static void probe_error(int log_fd, const char *step)
{
    int error = errno;

    dprintf(log_fd, "arch-rootfs: %s: %s\n", step, strerror(error));
}

static bool mmc_partition(const char *name, char *disk, size_t capacity)
{
    const char *partition, *end;
    size_t length;

    if (strncmp(name, "mmcblk", 6))
        return false;
    partition = name + 6;
    if (!isdigit((unsigned char)*partition))
        return false;
    partition += strspn(partition, "0123456789");
    if (*partition != 'p' || !isdigit((unsigned char)partition[1]))
        return false;
    end = partition + 1 + strspn(partition + 1, "0123456789");
    length = (size_t)(partition - name);
    if (*end || length >= capacity)
        return false;
    memcpy(disk, name, length);
    disk[length] = '\0';
    return true;
}

static int read_attr(const char *path, char *text, size_t capacity)
{
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    ssize_t count;

    if (fd < 0)
        return -1;
    count = read(fd, text, capacity - 1);
    close(fd);
    if (count < 0)
        return -1;
    if (count == (ssize_t)(capacity - 1)) {
        errno = EOVERFLOW;
        return -1;
    }
    text[count] = '\0';
    return 0;
}

static int find_userdata(dev_t *device, char selected[PATH_MAX])
{
    DIR *entries = opendir("/sys/class/block");
    struct dirent *entry;
    struct stat st;
    unsigned int selected_major = 0, selected_minor = 0;
    int fd;

    if (!entries)
        return -1;

    selected[0] = '\0';
    for (;;) {
        char disk[64], path[PATH_MAX], text[1024], extra;
        char *line, *save;
        unsigned int device_major = 0, device_minor = 0;
        bool found_major = false, found_minor = false, userdata = false;

        errno = 0;
        entry = readdir(entries);
        if (!entry) {
            if (errno)
                goto fail;
            break;
        }
        if (!mmc_partition(entry->d_name, disk, sizeof(disk)))
            continue;

        snprintf(path, sizeof(path), "/sys/class/block/%s/uevent", entry->d_name);
        if (read_attr(path, text, sizeof(text)))
            goto fail;
        for (line = strtok_r(text, "\n", &save); line;
             line = strtok_r(NULL, "\n", &save)) {
            if (!strcmp(line, "PARTNAME=userdata"))
                userdata = true;
            else if (sscanf(line, "MAJOR=%u%c", &device_major, &extra) == 1)
                found_major = true;
            else if (sscanf(line, "MINOR=%u%c", &device_minor, &extra) == 1)
                found_minor = true;
        }
        if (!userdata)
            continue;
        if (*selected) {
            errno = ENOTUNIQ;
            goto fail;
        }
        if (!found_major || !found_minor) {
            errno = EINVAL;
            goto fail;
        }
        snprintf(path, sizeof(path), "/sys/class/block/%s/device/type", disk);
        if (read_attr(path, text, sizeof(text)))
            goto fail;
        if (strcmp(text, "MMC\n")) {
            errno = ENODEV;
            goto fail;
        }
        snprintf(selected, PATH_MAX, "/dev/%s", entry->d_name);
        selected_major = device_major;
        selected_minor = device_minor;
    }
    closedir(entries);
    if (!*selected) {
        errno = ENOENT;
        return -1;
    }

    fd = open(selected, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0)
        return -1;
    if (fstat(fd, &st)) {
        int error = errno;

        close(fd);
        errno = error;
        return -1;
    }
    if (!S_ISBLK(st.st_mode) || major(st.st_rdev) != selected_major ||
        minor(st.st_rdev) != selected_minor) {
        close(fd);
        errno = ENODEV;
        return -1;
    }
    *device = st.st_rdev;
    return fd;

fail:
    {
        int error = errno;

        closedir(entries);
        errno = error;
        return -1;
    }
}

static int check_unmounted(dev_t device)
{
    FILE *mounts = fopen("/proc/self/mountinfo", "re");
    char *line = NULL;
    size_t capacity = 0;
    int error = 0;

    if (!mounts)
        return -1;
    while (getline(&line, &capacity, mounts) >= 0) {
        unsigned int device_major, device_minor;

        if (sscanf(line, "%*u %*u %u:%u", &device_major, &device_minor) != 2) {
            error = EINVAL;
            break;
        }
        if (device_major == major(device) && device_minor == minor(device)) {
            error = EBUSY;
            break;
        }
    }
    if (ferror(mounts) && !error)
        error = EIO;
    free(line);
    fclose(mounts);
    if (error) {
        errno = error;
        return -1;
    }
    return 0;
}

static int open_checked(int parent, const char *name, bool directory, int log_fd)
{
    int flags = directory ? O_DIRECTORY : O_NONBLOCK;
    int fd = openat(parent, name, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | flags);
    int error;
    struct stat st;

    if (fd < 0) {
        error = errno;
        dprintf(log_fd, "arch-rootfs: open %s: %s\n", name, strerror(error));
        errno = error;
        return -1;
    }
    if (fstat(fd, &st)) {
        error = errno;
    } else if ((directory ? !S_ISDIR(st.st_mode) : !S_ISREG(st.st_mode)) ||
               st.st_uid || ((st.st_mode & 0022) && strcmp(name, "archlinux"))) {
        error = EPERM;
        dprintf(log_fd, "arch-rootfs: unexpected %s ownership or mode: %u:%u %#o\n",
                name, st.st_uid, st.st_gid, st.st_mode);
    } else {
        if (!strcmp(name, "archlinux"))
            dprintf(log_fd, "arch-rootfs: tree directory owner %u:%u mode %#o\n",
                    st.st_uid, st.st_gid, st.st_mode);
        return fd;
    }
    close(fd);
    errno = error;
    return -1;
}

static int check_arm64_elf(int parent, const char *name, int log_fd)
{
    unsigned char elf[sizeof(Elf64_Ehdr)];
    int fd = open_checked(parent, name, false, log_fd);
    ssize_t count;
    struct stat st;

    if (fd < 0)
        return -1;
    if (fstat(fd, &st)) {
        int error = errno;

        close(fd);
        errno = error;
        return -1;
    }
    count = read(fd, elf, sizeof(elf));
    close(fd);
    if (count < 0)
        return -1;
    if (!(st.st_mode & S_IXOTH) || count != (ssize_t)sizeof(elf) ||
        memcmp(elf, ELFMAG, SELFMAG) || elf[EI_CLASS] != ELFCLASS64 ||
        elf[EI_DATA] != ELFDATA2LSB || elf[EI_VERSION] != EV_CURRENT ||
        (elf[16] != ET_EXEC && elf[16] != ET_DYN) || elf[17] ||
        elf[18] != EM_AARCH64 || elf[19]) {
        errno = ENOEXEC;
        return -1;
    }
    return 0;
}

static int check_arch_tree(int root_fd, bool shell, int log_fd)
{
    int etc = -1, release = -1, usr = -1, lib = -1, bin = -1, result = -1;
    int error;

    etc = open_checked(root_fd, "etc", true, log_fd);
    if (etc < 0)
        goto out;
    release = open_checked(etc, "arch-release", false, log_fd);
    if (release < 0)
        goto out;
    usr = open_checked(root_fd, "usr", true, log_fd);
    if (usr < 0)
        goto out;
    lib = open_checked(usr, "lib", true, log_fd);
    if (lib < 0 || check_arm64_elf(lib, "ld-linux-aarch64.so.1", log_fd))
        goto out;
    bin = shell ? open_checked(usr, "bin", true, log_fd) :
                  open_checked(lib, "systemd", true, log_fd);
    if (bin < 0 || check_arm64_elf(bin, shell ? "bash" : "systemd", log_fd))
        goto out;
    result = 0;

out:
    error = errno;
    if (bin >= 0)
        close(bin);
    if (lib >= 0)
        close(lib);
    if (usr >= 0)
        close(usr);
    if (release >= 0)
        close(release);
    if (etc >= 0)
        close(etc);
    errno = error;
    return result;
}

static volatile sig_atomic_t stop_shell;

static void stop_shell_session(int sig)
{
    stop_shell = sig;
}

static int install_shell_signals(void)
{
    struct sigaction action = {.sa_handler = stop_shell_session};

    if (signal(SIGINT, SIG_IGN) == SIG_ERR || signal(SIGQUIT, SIG_IGN) == SIG_ERR ||
        signal(SIGTTOU, SIG_IGN) == SIG_ERR)
        return -1;
    sigemptyset(&action.sa_mask);
    return sigaction(SIGHUP, &action, NULL) || sigaction(SIGTERM, &action, NULL);
}

static int make_shell_foreground(void)
{
    if (setpgid(0, 0) || tcsetpgrp(STDIN_FILENO, getpgrp()))
        return -1;
    if (signal(SIGINT, SIG_DFL) == SIG_ERR || signal(SIGQUIT, SIG_DFL) == SIG_ERR ||
        signal(SIGTTOU, SIG_DFL) == SIG_ERR || signal(SIGHUP, SIG_DFL) == SIG_ERR ||
        signal(SIGTERM, SIG_DFL) == SIG_ERR)
        return -1;
    return 0;
}

static void fail_arch_exec(int status_fd, int log_fd, const char *step, int status)
{
    int error = errno;

    if (status_fd >= 0) {
        ssize_t n;

        do {
            n = write(status_fd, "F", 1);
        } while (n < 0 && errno == EINTR);
    }
    errno = error;
    probe_error(log_fd, step);
    _exit(status);
}

static int run_arch_program(int root_fd, int log_fd, bool shell)
{
    pid_t supervisor = getpid();
    int exec_status[2] = {-1, -1}, status;
    pid_t child;

    if (shell && pipe2(exec_status, O_CLOEXEC))
        return -1;
    child = fork();
    if (child < 0) {
        if (shell) {
            int error = errno;

            close(exec_status[0]);
            close(exec_status[1]);
            errno = error;
        }
        return -1;
    }
    if (!child) {
        char *version_argv[] = {"/usr/lib/systemd/systemd", "--version", NULL};
        char *version_env[] = {"LANG=C", "PATH=/usr/bin", NULL};
        char *shell_argv[] = {"/usr/bin/bash", "--noprofile", "--norc", "-il", NULL};
        char *shell_env[] = {"LANG=C", "PATH=/usr/bin", "TERM=xterm", "HOME=/root",
                             "USER=root", "LOGNAME=root", "SHELL=/usr/bin/bash",
                             "HISTFILE=/dev/null", "PS1=[arch \\u@vp19 \\W]\\$ ", NULL};
        char **argv = shell ? shell_argv : version_argv;
        char **env = shell ? shell_env : version_env;
        unsigned int id = shell ? 0 : 65534;
        int input = shell ? STDIN_FILENO : open("/dev/null", O_RDONLY | O_CLOEXEC);
        int status_fd = exec_status[1];
        unsigned int first = status_fd < 0 ? 3U : (unsigned int)status_fd + 1;

        if (shell)
            close(exec_status[0]);
        if (input < 0 || (shell && make_shell_foreground()) ||
            (!shell && (dup2(input, STDIN_FILENO) < 0 ||
                        dup2(log_fd, STDOUT_FILENO) < 0 || dup2(log_fd, STDERR_FILENO) < 0)) ||
            fchdir(root_fd) || chroot(".") || chdir(shell ? "/root" : "/") ||
            setgroups(0, NULL) || setresgid(id, id, id) || setresuid(id, id, id) ||
            (!shell && prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) ||
            prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != supervisor)
            fail_arch_exec(status_fd, shell ? STDERR_FILENO : log_fd, "prepare Arch process", 126);
        if ((status_fd > 3 && syscall(SYS_close_range, 3U, first - 2, 0U)) ||
            syscall(SYS_close_range, first, ~0U, 0U))
            fail_arch_exec(status_fd, STDERR_FILENO, "close inherited file descriptors", 126);
        if (!shell)
            alarm(10);
        execve(argv[0], argv, env);
        fail_arch_exec(status_fd, STDERR_FILENO, "exec Arch process", 127);
    }
    if (shell)
        close(exec_status[1]);

    for (;;) {
        pid_t finished;

        if (shell && stop_shell) {
            /* The shell may already have become its own process group. */
            kill(-child, SIGKILL);
            kill(child, SIGKILL);
        }
        finished = waitpid(child, &status, shell ? WNOHANG : 0);
        if (finished == child)
            break;
        if (finished < 0 && errno != EINTR) {
            if (shell) {
                int error = errno;

                close(exec_status[0]);
                errno = error;
            }
            return -1;
        }
        if (shell) {
            const struct timespec interval = {.tv_nsec = 50000000};

            nanosleep(&interval, NULL);
        }
    }
    if (shell) {
        char error;
        ssize_t n;

        /* Successful exec closes the only writer without reporting failure. */
        do {
            n = read(exec_status[0], &error, 1);
        } while (n < 0 && errno == EINTR);
        close(exec_status[0]);
        if (n == 0 && WIFEXITED(status))
            return WEXITSTATUS(status);
        errno = WIFSIGNALED(status) ? EINTR : EIO;
        return -1;
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status)) {
        dprintf(log_fd, "arch-rootfs: systemd --version failed (wait status %#x)\n", status);
        errno = EIO;
        return -1;
    }
    return 0;
}

static int mount_arch_fs(int root, const char *name, const char *mountpoint,
                         const char *type, unsigned long flags, const char *options,
                         char path[PATH_MAX])
{
    int target = openat(root, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    int result = -1, error;
    struct stat st;

    if (target < 0)
        return -1;
    if (!fstat(target, &st)) {
        if (st.st_uid) {
            errno = EPERM;
        } else {
            snprintf(path, PATH_MAX, "%s/archlinux/%s", mountpoint, name);
            result = mount(type, path, type, flags, options);
        }
    }
    error = errno;
    close(target);
    if (result)
        errno = error;
    return result;
}

static int expose_shell_pty(int dev, const char *dev_path)
{
    char target[PATH_MAX];

    if (mkdirat(dev, "pts", 0755))
        return -1;
    if (snprintf(target, sizeof(target), "%s/pts", dev_path) >= (int)sizeof(target)) {
        errno = ENAMETOOLONG;
        return -1;
    }
    /* Keep the devpts directory entries and their inode numbers visible to ttyname(). */
    return mount("/dev/pts", target, NULL, MS_BIND, NULL);
}

static int create_arch_devices(int root, const char *dev_path, int log_fd)
{
    int dev = open_checked(root, "dev", true, log_fd);
    int result, error;

    if (dev < 0)
        return -1;
    umask(0);
    result = mknodat(dev, "null", S_IFCHR | 0666, makedev(1, 3)) ||
             mknodat(dev, "zero", S_IFCHR | 0666, makedev(1, 5)) ||
             mknodat(dev, "urandom", S_IFCHR | 0666, makedev(1, 9)) ||
             mknodat(dev, "tty", S_IFCHR | 0666, makedev(5, 0));
    error = errno;
    umask(022);
    if (!result) {
        result = expose_shell_pty(dev, dev_path);
        error = errno;
    }
    close(dev);
    errno = error;
    return result ? -1 : 0;
}

/* Run only in a dedicated forked child. Logs are written to log_fd. */
static int arch_session(int log_fd, bool shell)
{
    const char *step = shell ? "start writable Arch root shell" : "start read-only probe";
    char mountpoint[] = "/run/arch-rootfs.XXXXXX";
    char source[PATH_MAX], proc_path[PATH_MAX], sys_path[PATH_MAX];
    char tmp_path[PATH_MAX], dev_path[PATH_MAX];
    dev_t device;
    int block = -1, data = -1, root = -1, result = -1;
    int readonly, lock_readonly = 1, unlocked = 0;
    bool locked = false, directory = false, mounted = false;
    bool proc_mounted = false, sys_mounted = false, dev_mounted = false, tmp_mounted = false;

    if (geteuid() || getpid() == 1) {
        errno = EPERM;
        goto out;
    }
    step = "prepare Arch shell terminal";
    if (shell) {
        if (!isatty(STDIN_FILENO) || !isatty(STDOUT_FILENO)) {
            errno = ENOTTY;
            goto out;
        }
        if (install_shell_signals())
            goto out;
    }
    step = "make private mount namespace";
    if (unshare(CLONE_NEWNS) || mount(NULL, "/", NULL, MS_REC | MS_PRIVATE, NULL))
        goto out;
    step = "find unique eMMC GPT userdata block device";
    block = find_userdata(&device, source);
    if (block < 0)
        goto out;
    /* The boot probe can hold a read-only block flag in another mount namespace. */
    step = "serialize userdata mount with Arch probe or shell";
    if (flock(block, shell ? LOCK_EX : LOCK_EX | LOCK_NB))
        goto out;
    step = "check userdata is unmounted";
    if (check_unmounted(device))
        goto out;
    step = "read userdata block device flags";
    if (ioctl(block, BLKROGET, &readonly))
        goto out;
    if (shell && readonly) {
        step = "require a writable userdata block device";
        errno = EROFS;
        goto out;
    }
    if (!shell && !readonly) {
        step = "lock userdata block device read-only";
        if (ioctl(block, BLKROSET, &lock_readonly))
            goto out;
        locked = true;
        step = "verify userdata block read-only flag";
        if (ioctl(block, BLKROGET, &readonly))
            goto out;
        if (!readonly) {
            errno = EIO;
            goto out;
        }
    }

    step = "create private userdata mountpoint";
    if (!mkdtemp(mountpoint))
        goto out;
    directory = true;
    step = shell ? "mount userdata F2FS read-write" : "mount userdata F2FS read-only (norecovery)";
    if (mount(source, mountpoint, "f2fs", MS_NOSUID | MS_NODEV | (shell ? 0 : MS_RDONLY),
              shell ? NULL : "norecovery"))
        goto out;
    mounted = true;
    dprintf(log_fd, "arch-rootfs: mounted userdata %u:%u %s\n", major(device), minor(device),
            shell ? "read-write" : "read-only (norecovery)");

    step = shell ? "verify Arch directory, release marker, loader and bash" :
                   "verify Arch directory, release marker, loader and systemd";
    data = open(mountpoint, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (data < 0)
        goto out;
    root = open_checked(data, "archlinux", true, log_fd);
    if (root < 0 || check_arch_tree(root, shell, log_fd))
        goto out;
    if (shell) {
        unsigned long kernel_fs_flags = MS_NOSUID | MS_NODEV | MS_NOEXEC;

        step = "mount private Arch /proc";
        if (mount_arch_fs(root, "proc", mountpoint, "proc", kernel_fs_flags, NULL, proc_path))
            goto out;
        proc_mounted = true;
        step = "mount private Arch /sys";
        if (mount_arch_fs(root, "sys", mountpoint, "sysfs", kernel_fs_flags, NULL, sys_path))
            goto out;
        sys_mounted = true;
        step = "mount private Arch /tmp";
        if (mount_arch_fs(root, "tmp", mountpoint, "tmpfs", MS_NOSUID | MS_NODEV,
                          "mode=1777,size=16M", tmp_path))
            goto out;
        tmp_mounted = true;
        step = "mount private Arch /dev";
        if (mount_arch_fs(root, "dev", mountpoint, "tmpfs", MS_NOSUID | MS_NOEXEC,
                          "mode=0755,size=1M", dev_path))
            goto out;
        dev_mounted = true;
        step = "create minimal Arch device nodes";
        if (create_arch_devices(root, dev_path, log_fd))
            goto out;
    }
    step = shell ? "start writable Arch root shell" : "run Arch systemd --version in read-only chroot";
    if (shell && stop_shell) {
        errno = EINTR;
        goto out;
    }
    int status = run_arch_program(root, log_fd, shell);

    if (status < 0)
        goto out;
    result = status;
    step = NULL;

out:
    if (result < 0 && step) {
        int error = errno;

        probe_error(log_fd, step);
        if (shell && log_fd != STDERR_FILENO) {
            errno = error;
            probe_error(STDERR_FILENO, step);
        }
    }
    if (dev_mounted && umount2(dev_path, MNT_DETACH)) {
        probe_error(log_fd, "detach private Arch /dev");
        result = -1;
    }
    if (tmp_mounted && umount2(tmp_path, MNT_DETACH)) {
        probe_error(log_fd, "detach private Arch /tmp");
        result = -1;
    }
    if (sys_mounted && umount2(sys_path, MNT_DETACH)) {
        probe_error(log_fd, "detach private Arch /sys");
        result = -1;
    }
    if (proc_mounted && umount2(proc_path, MNT_DETACH)) {
        probe_error(log_fd, "detach private Arch /proc");
        result = -1;
    }
    if (root >= 0)
        close(root);
    if (data >= 0)
        close(data);
    if (mounted) {
        if (umount(mountpoint)) {
            probe_error(log_fd, locked ? "unmount userdata; block remains read-only" : "unmount userdata");
            result = -1;
        } else {
            mounted = false;
        }
    }
    if (locked && !mounted && ioctl(block, BLKROSET, &unlocked)) {
        probe_error(log_fd, "restore original userdata block flags");
        result = -1;
    }
    if (block >= 0)
        close(block);
    if (directory && !mounted && rmdir(mountpoint)) {
        probe_error(log_fd, "remove temporary mountpoint");
        result = -1;
    }
    if (!result && !shell)
        dprintf(log_fd, "arch-rootfs: read-only probe passed and userdata unmounted\n");
    return result;
}

int vp19_arch_rootfs_probe(int log_fd)
{
    return arch_session(log_fd, false) < 0;
}

int vp19_arch_rootfs_shell(int log_fd)
{
    return arch_session(log_fd, true);
}

int vp19_arch_live_shell(int log_fd)
{
    if (install_shell_signals())
        return -1;
    int root = open("/", O_RDONLY | O_DIRECTORY | O_CLOEXEC);

    if (root < 0)
        return -1;
    int status = run_arch_program(root, log_fd, true);

    close(root);
    return status;
}

#ifdef ARCH_BOOT_SYSTEMD
static int stage_file(const char *source, const char *target, mode_t mode)
{
    int in = open(source, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
    if (in < 0)
        return -1;
    int out = open(target, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, mode);
    int result = out < 0 ? -1 : 0;

    if (out >= 0) {
        char data[16384];
        ssize_t n;

        while ((n = TEMP_FAILURE_RETRY(read(in, data, sizeof(data)))) > 0) {
            for (ssize_t offset = 0; offset < n;) {
                ssize_t written = TEMP_FAILURE_RETRY(write(out, data + offset, n - offset));

                if (written <= 0) {
                    if (!written)
                        errno = EIO;
                    result = -1;
                    break;
                }
                offset += written;
            }
            if (result)
                break;
        }
        if (n < 0)
            result = -1;
        int error = errno;

        if (close(out) && !result)
            result = -1;
        else
            errno = error;
    }
    int error = errno;

    close(in);
    if (result && out >= 0)
        unlink(target);
    errno = error;
    return result;
}

static int stage_u2s_service(const char *key)
{
    static const char unit[] =
        "[Unit]\n"
        "Description=Authenticated U2S development console\n"
        "DefaultDependencies=no\n"
        "Before=sysinit.target shutdown.target\n"
        "Conflicts=shutdown.target\n"
        "[Service]\n"
        "ExecStart=/run/vp19-u2s/control --arch-root\n"
        "Restart=on-failure\n";
    static const char unit_path[] = "/run/systemd/system/vp19-u2s.service";

    if (mkdir("/run/vp19-u2s", 0700) ||
        stage_file("/init", "/run/vp19-u2s/control", 0700) ||
        stage_file(key, "/run/vp19-u2s/control.key", 0600) ||
        (mkdir("/run/systemd", 0755) && errno != EEXIST) ||
        (mkdir("/run/systemd/system", 0755) && errno != EEXIST) ||
        mkdir("/run/systemd/system/sysinit.target.wants", 0755) ||
        symlink("/dev/null", "/run/systemd/system/sshd.service"))
        return -1;

    int fd = open(unit_path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC | O_NOFOLLOW, 0644);
    if (fd < 0)
        return -1;
    ssize_t n = TEMP_FAILURE_RETRY(write(fd, unit, sizeof(unit) - 1));
    int error = errno;

    if (close(fd) && n == sizeof(unit) - 1)
        return -1;
    if (n != sizeof(unit) - 1) {
        errno = n < 0 ? error : EIO;
        return -1;
    }
    return symlink("../vp19-u2s.service", "/run/systemd/system/sysinit.target.wants/vp19-u2s.service");
}

static void enable_systemd_console_debug(int log_fd)
{
    int fd = open("/proc/sys/kernel/printk", O_WRONLY | O_CLOEXEC);

    if (fd < 0) {
        probe_error(log_fd, "open console loglevel for systemd debugging");
        return;
    }
    if (TEMP_FAILURE_RETRY(write(fd, "8\n", 2)) != 2)
        probe_error(log_fd, "set console loglevel for systemd debugging");
    close(fd);
}

static void log_proc_paths(int log_fd, const char *phase)
{
    static const char *const paths[] = {
        "/proc/self", "/proc/1/root", "/proc/self/root", "/proc/self/exe",
    };

    dprintf(log_fd, "arch-rootfs: proc path checks %s\n", phase);
    for (size_t i = 0; i < sizeof(paths) / sizeof(paths[0]); i++) {
        struct stat info;
        char link[PATH_MAX];
        ssize_t length = readlink(paths[i], link, sizeof(link) - 1);
        int read_error = length < 0 ? errno : 0;
        int fd = open(paths[i], O_PATH | O_CLOEXEC);
        int open_error = fd < 0 ? errno : 0;
        int stat_error = stat(paths[i], &info) < 0 ? errno : 0;

        if (length >= 0)
            link[length] = '\0';
        dprintf(log_fd, "arch-rootfs: %s -> %s; open=%d stat=%d\n",
                paths[i], read_error ? strerror(read_error) : link, open_error, stat_error);
        if (fd >= 0)
            close(fd);
    }
}

static void test_generator_mount(int log_fd)
{
    pid_t child = syscall(SYS_clone, SIGCHLD | CLONE_NEWNS, 0, 0, 0, 0);

    if (child < 0) {
        probe_error(log_fd, "fork mount diagnostics");
        return;
    }
    if (child == 0) {
        char path[64];

        if (mount(NULL, "/", NULL, MS_REC | MS_SLAVE, NULL)) {
            probe_error(log_fd, "prepare generator mount namespace");
            _exit(1);
        }
        int fd = open("/tmp/", O_PATH | O_CLOEXEC | O_NOFOLLOW);
        if (fd < 0) {
            probe_error(log_fd, "open generator mount target /tmp/");
            _exit(1);
        }
        snprintf(path, sizeof(path), "/proc/self/fd/%d", fd);
        int mount_error = mount("tmpfs", path, "tmpfs", MS_NOSUID | MS_NODEV,
                                "mode=1777,size=16M,nr_inodes=4k") < 0 ? errno : 0;
        struct stat st;
        int stat_error = syscall(SYS_newfstatat, AT_FDCWD, path, &st, 0) < 0 ? errno : 0;
        struct statx stx;
        int statx_error = syscall(SYS_statx, AT_FDCWD, path, AT_NO_AUTOMOUNT,
                                  STATX_BASIC_STATS, &stx) < 0 ? errno : 0;
        dprintf(log_fd, "arch-rootfs: generator fd %s mount=%d fstatat=%d statx=%d\n",
                path, mount_error, stat_error, statx_error);
        close(fd);
        _exit(0);
    }
    if (TEMP_FAILURE_RETRY(waitpid(child, NULL, 0)) < 0)
        probe_error(log_fd, "wait for mount diagnostics");
}

static void log_arch_mounts(int log_fd)
{
    FILE *mounts = fopen("/proc/self/mountinfo", "re");
    if (!mounts) {
        probe_error(log_fd, "read Arch mount table");
        return;
    }
    char *line = NULL;
    size_t capacity = 0;

    while (getline(&line, &capacity, mounts) >= 0)
        dprintf(log_fd, "arch-rootfs: mountinfo %s", line);
    free(line);
    fclose(mounts);
}

static int trace_write(int dir, const char *file, const char *value)
{
    int fd = openat(dir, file, O_WRONLY | O_CLOEXEC);
    if (fd < 0)
        return -1;
    size_t size = strlen(value);
    ssize_t written = TEMP_FAILURE_RETRY(write(fd, value, size));
    int error = written < 0 ? errno : EIO;

    close(fd);
    if (written == (ssize_t)size)
        return 0;
    errno = error;
    return -1;
}

static void trace_systemd_mounts(int log_fd)
{
    static const char directory[] = "/sys/kernel/tracing/instances/arch-rootfs";
    static const char *const events[] = {
        "mount", "openat", "openat2", "open_tree", "move_mount", "newfstatat",
        "statx", "name_to_handle_at",
    };

    if ((mount("tracefs", "/sys/kernel/tracing", "tracefs", 0, NULL) && errno != EBUSY) ||
        mkdir(directory, 0700)) {
        probe_error(log_fd, "create systemd trace instance");
        return;
    }
    int dir = open(directory, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dir < 0) {
        probe_error(log_fd, "open systemd trace instance");
        return;
    }
    if (trace_write(dir, "options/event-fork", "1") ||
        trace_write(dir, "set_event_pid", "1")) {
        probe_error(log_fd, "limit trace to PID 1 and children");
        close(dir);
        return;
    }
    for (size_t i = 0; i < sizeof(events) / sizeof(events[0]); i++) {
        char filter[96], enable[96];
        snprintf(filter, sizeof(filter), "events/syscalls/sys_exit_%s/filter", events[i]);
        snprintf(enable, sizeof(enable), "events/syscalls/sys_exit_%s/enable", events[i]);
        if ((i && trace_write(dir, filter, "ret == -40")) || trace_write(dir, enable, "1"))
            probe_error(log_fd, events[i]);
    }

    pid_t child = fork();
    if (child < 0)
        probe_error(log_fd, "fork systemd trace reader");
    if (child == 0) {
        sleep(8);
        if (trace_write(dir, "tracing_on", "0"))
            probe_error(log_fd, "stop systemd tracing");
        int fd = openat(dir, "trace", O_RDONLY | O_CLOEXEC);
        FILE *trace = fd < 0 ? NULL : fdopen(fd, "r");
        if (!trace) {
            probe_error(log_fd, "read systemd mount trace");
            _exit(1);
        }
        char line[512];

        while (fgets(line, sizeof(line), trace))
            if (strstr(line, "sys_") || strstr(line, " -> "))
                dprintf(log_fd, "arch-rootfs trace: %s", line);
        fclose(trace);
        _exit(0);
    }
    close(dir);
}

bool vp19_arch_boot_systemd(const char *key_path, int log_fd)
{
    static const char *const mounts[] = {"/proc", "/sys", "/dev", "/run"};
    static const char data_path[] = "/vp19-data";
    static const char newroot[] = "/vp19-arch";
    const char *step = "find unique eMMC GPT userdata block device";
    char source[PATH_MAX], target[64];
    dev_t device;
    int block = -1, root = -1, readonly = 0;
    size_t moved = 0;
    bool data_mounted = false, root_mounted = false;

    for (unsigned int attempt = 0; attempt < 30; attempt++) {
        block = find_userdata(&device, source);
        if (block >= 0 || (errno != ENOENT && errno != ENXIO))
            break;
        usleep(100000);
    }
    if (block < 0)
        goto fallback;
    step = "verify that userdata is writable and unmounted";
    if (check_unmounted(device) || ioctl(block, BLKROGET, &readonly))
        goto fallback;
    if (readonly) {
        errno = EROFS;
        goto fallback;
    }
    step = "mount Arch F2FS root";
    if (mount(NULL, "/", NULL, MS_REC | MS_PRIVATE, NULL) ||
        (mkdir(data_path, 0700) && errno != EEXIST) ||
        (mkdir(newroot, 0700) && errno != EEXIST) ||
        mount(source, data_path, "f2fs", 0, NULL))
        goto fallback;
    data_mounted = true;
    root = open("/vp19-data/archlinux", O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    step = "verify Arch systemd and Bash";
    if (root < 0 || check_arch_tree(root, false, log_fd) || check_arch_tree(root, true, log_fd))
        goto fallback;
    struct stat root_stat;

    if (fstat(root, &root_stat))
        goto fallback;
    if (root_stat.st_uid || (root_stat.st_mode & 0022)) {
        errno = EPERM;
        goto fallback;
    }
    for (size_t i = 0; i < sizeof(mounts) / sizeof(mounts[0]); i++) {
        int dir = open_checked(root, mounts[i] + 1, true, log_fd);

        if (dir < 0)
            goto fallback;
        close(dir);
    }
    int status = run_arch_program(root, log_fd, false);
    if (status) {
        if (status > 0)
            errno = ENOEXEC;
        goto fallback;
    }
    close(root);
    root = -1;
    step = "bind Arch root";
    if (mount("/vp19-data/archlinux", newroot, NULL, MS_BIND, NULL))
        goto fallback;
    root_mounted = true;
    if (umount(data_path))
        goto fallback;
    data_mounted = false;
    close(block);
    block = -1;
    step = "stage authenticated U2S system service";
    if (stage_u2s_service(key_path))
        goto fallback;
    step = "move kernel mounts into Arch root";
    for (; moved < sizeof(mounts) / sizeof(mounts[0]); moved++) {
        snprintf(target, sizeof(target), "%s%s", newroot, mounts[moved]);
        if (mount(mounts[moved], target, NULL, MS_MOVE, NULL))
            goto fallback;
    }
    step = "pivot into Arch root";
    if (chdir(newroot) || syscall(SYS_pivot_root, ".", "."))
        goto fallback;
    if (umount2(".", MNT_DETACH))
        probe_error(log_fd, "detach old initramfs");
    if (chdir("/"))
        probe_error(log_fd, "enter Arch root directory");

    int console = open("/dev/console", O_RDWR | O_NOCTTY | O_CLOEXEC);
    if (console >= 0) {
        for (int fd = 0; fd <= STDERR_FILENO; fd++) {
            if (dup2(console, fd) < 0)
                probe_error(log_fd, "redirect systemd console");
        }
        if (console > STDERR_FILENO)
            close(console);
    }
    dprintf(log_fd, "arch-rootfs: starting systemd as PID 1 on %s:/archlinux\n", source);
    enable_systemd_console_debug(log_fd);
    log_arch_mounts(log_fd);
    log_proc_paths(log_fd, "after pivot");
    test_generator_mount(log_fd);
    trace_systemd_mounts(log_fd);
    char *argv[] = {"/usr/lib/systemd/systemd", NULL};
    char *env[] = {"HOME=/", "TERM=linux", "PATH=/usr/local/sbin:/usr/local/bin:/usr/bin",
                   "SYSTEMD_LOG_LEVEL=debug", "SYSTEMD_LOG_TARGET=kmsg", NULL};

    execve(argv[0], argv, env);
    probe_error(log_fd, "exec systemd; starting U2S in Arch root");
    return true;

fallback:
    probe_error(log_fd, step);
    if (chdir("/"))
        probe_error(log_fd, "return to initramfs");
    while (moved) {
        --moved;
        snprintf(target, sizeof(target), "%s%s", newroot, mounts[moved]);
        if (mount(target, mounts[moved], NULL, MS_MOVE, NULL))
            probe_error(log_fd, "restore initramfs mount");
    }
    if (root >= 0)
        close(root);
    if (root_mounted && umount(newroot))
        probe_error(log_fd, "unbind Arch root");
    if (data_mounted && umount(data_path))
        probe_error(log_fd, "unmount staged userdata");
    if (block >= 0)
        close(block);
    return false;
}
#endif
