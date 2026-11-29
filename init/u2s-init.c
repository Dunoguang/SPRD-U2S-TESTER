#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <linux/magic.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/reboot.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <sys/types.h>
#include <sys/utsname.h>
#include <sys/wait.h>
#include <termios.h>
#include <time.h>
#include <unistd.h>

#ifdef ARCH_ROOTFS_PROBE
int vp19_arch_rootfs_probe(int log_fd);
int vp19_arch_rootfs_shell(int log_fd);
int vp19_arch_live_shell(int log_fd);
#ifdef ARCH_BOOT_SYSTEMD
bool vp19_arch_boot_systemd(const char *key_path, int log_fd);
#endif
#endif

#define U2S_FILE_FEATURE "FILE_V2,FILE_CHUNK_65535"
#define U2S_FEATURES "CRADLE_PARALLEL,INIT_EXIT," U2S_FILE_FEATURE

enum {
    CHUNK = 768,
    FILE_WINDOW = 16 * CHUNK,
    LARGE_FILE_CHUNK = 65535,
    LARGE_FILE_LINE = 4 * ((LARGE_FILE_CHUNK + 2) / 3) + 64,
    LINE_CAP = 4096,
    REPLY_CAP = LARGE_FILE_LINE + 32768,
    REPLY_WATERMARK = 8192,
    NAME_CAP = 256,
    TOKEN_CAP = 128,
    MAX_ARGS = 32,
    FILE_CAP = 32 * 1024 * 1024,
    EXEC_CAP = 4 * 1024 * 1024,
    GREETING_MS = 1000,
    TRANSFER_MS = 30000,
    EXEC_MS = 60000,
    RESTART_DELAY_MS = 500,
    REPLY_DRAIN_MS = 1500,
};

static const char alphabet[] =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

enum operation_kind { IDLE, UPLOAD, DOWNLOAD, EXECUTE, SHELL };

struct operation {
    enum operation_kind kind;
    char id[9];
    char name[NAME_CAP];
    char temp[32];
    int fd;
    int status_fd;
    pid_t child;
    bool child_done;
    bool restart_on_exit;
    int child_status;
    size_t total;
    size_t count;
    uint64_t expires;
    unsigned char input[LINE_CAP];
    size_t input_size;
};

struct file_transfer {
    enum operation_kind kind;
    int fd;
    char id[9];
    char name[NAME_CAP];
    char partial[64];
    size_t chunk;
    size_t total;
    size_t offset;
    size_t end;
    uint32_t checksum;
    uint32_t expected;
    uint64_t expires;
};

struct controller {
    const char *tty_path;
    const char *root_path;
    int tty;
    int root;
    bool system_root;
    bool authenticated;
    bool greeted;
    bool reconnect;
    uint64_t reboot_at;
    int panic_fd;
    size_t panic_reply_bytes;
    unsigned char key[TOKEN_CAP];
    size_t key_len;
    char line[LARGE_FILE_LINE];
    size_t line_len;
    bool discard_line;
    char reply[REPLY_CAP];
    size_t reply_head;
    size_t reply_tail;
    struct operation op;
    struct file_transfer file;
    unsigned char file_block[LARGE_FILE_CHUNK];
};

static volatile sig_atomic_t stopped;

static void stop(int signo)
{
    (void)signo;
    stopped = 1;
}

static uint64_t now_ms(void)
{
    struct timespec clock;

    clock_gettime(CLOCK_MONOTONIC, &clock);
    return (uint64_t)clock.tv_sec * 1000 + clock.tv_nsec / 1000000;
}

static void b64_encode(const unsigned char *input, size_t size, char *out)
{
    size_t i;

    for (i = 0; i < size; i += 3) {
        unsigned int a = input[i];
        unsigned int b = i + 1 < size ? input[i + 1] : 0;
        unsigned int c = i + 2 < size ? input[i + 2] : 0;

        *out++ = alphabet[a >> 2];
        *out++ = alphabet[((a & 3) << 4) | (b >> 4)];
        *out++ = i + 1 < size ? alphabet[((b & 15) << 2) | (c >> 6)] : '=';
        *out++ = i + 2 < size ? alphabet[c & 63] : '=';
    }
    *out = '\0';
}

static int b64_digit(char ch)
{
    const char *digit = strchr(alphabet, ch);

    return ch && digit ? (int)(digit - alphabet) : -1;
}

static ssize_t b64_decode(const char *input, unsigned char *out, size_t cap)
{
    size_t len = strlen(input), size = 0;

    if (len % 4)
        return -1;

    for (size_t i = 0; i < len; i += 4) {
        int a = b64_digit(input[i]);
        int b = b64_digit(input[i + 1]);
        int c = b64_digit(input[i + 2]);
        int d = b64_digit(input[i + 3]);
        bool last = len - i == 4;

        if (a < 0 || b < 0 || size == cap)
            return -1;
        out[size++] = (a << 2) | (b >> 4);
        if (input[i + 2] == '=') {
            if (!last || input[i + 3] != '=' || (b & 15))
                return -1;
            break;
        }
        if (c < 0 || size == cap)
            return -1;
        out[size++] = (b << 4) | (c >> 2);
        if (input[i + 3] == '=') {
            if (!last || (c & 3))
                return -1;
            break;
        }
        if (d < 0 || size == cap)
            return -1;
        out[size++] = (c << 6) | d;
    }
    return size;
}

static size_t reply_pending(const struct controller *s)
{
    return s->reply_tail - s->reply_head;
}

static void reply(struct controller *s, const char *id, const char *kind,
                  const char *payload)
{
    char header[64];
    int prefix = snprintf(header, sizeof(header), "\nU2S/1 %s %s%s", id,
                          kind, payload ? " " : "");
    size_t length = payload ? strlen(payload) : 0;
    size_t bytes = prefix + length + 1;

    if (prefix < 0 || (size_t)prefix >= sizeof(header) ||
        bytes > sizeof(s->reply) - reply_pending(s)) {
        s->reconnect = true;
        return;
    }
    if (bytes > sizeof(s->reply) - s->reply_tail) {
        size_t remaining = reply_pending(s);

        memmove(s->reply, s->reply + s->reply_head, remaining);
        s->reply_head = 0;
        s->reply_tail = remaining;
    }
    memcpy(s->reply + s->reply_tail, header, prefix);
    s->reply_tail += prefix;
    if (payload) {
        memcpy(s->reply + s->reply_tail, payload, length);
        s->reply_tail += length;
    }
    s->reply[s->reply_tail++] = '\n';
}

static void reply_size(struct controller *s, const char *id, size_t size)
{
    char value[32];

    snprintf(value, sizeof(value), "%zu", size);
    reply(s, id, "OK", value);
}

static void reply_error(struct controller *s, const char *id, const char *msg)
{
    char encoded[CHUNK / 3 * 4 + 1];

    b64_encode((const unsigned char *)msg, strlen(msg), encoded);
    reply(s, id, "ERR", encoded);
}

static void clear_operation(struct controller *s)
{
    struct operation *op = &s->op;

    if (op->fd >= 0)
        close(op->fd);
    if (op->kind == SHELL)
        close(op->status_fd);
    if (*op->temp)
        unlinkat(s->root, op->temp, 0);
    if (op->child > 0 && !op->child_done && op->kind == SHELL)
        kill(op->child, SIGTERM);
    if (op->child > 0 && op->kind == EXECUTE)
        kill(-op->child, SIGKILL);
    *op = (struct operation){.fd = -1};
}

static void fail_operation(struct controller *s, const char *msg)
{
    reply_error(s, s->op.id, msg);
    clear_operation(s);
}

static bool basename_decode(const char *encoded, char name[NAME_CAP])
{
    ssize_t len = b64_decode(encoded, (unsigned char *)name, NAME_CAP - 1);

    if (len < 1 || memchr(name, 0, len) || memchr(name, '/', len) ||
        memchr(name, '\\', len))
        return false;
    name[len] = '\0';
    return strcmp(name, ".") && strcmp(name, "..") &&
           strncmp(name, ".u2s-upload-", strlen(".u2s-upload-"));
}

static bool parse_length(const char *text, size_t *size)
{
    size_t value = 0;

    if (!*text)
        return false;
    for (const char *p = text; *p; ++p) {
        if (*p < '0' || *p > '9')
            return false;
        value = 10 * value + (*p - '0');
        if (value > FILE_CAP)
            return false;
    }
    *size = value;
    return true;
}

static bool writable_destination(int root, const char *name)
{
    struct stat st;

    if (fstatat(root, name, &st, AT_SYMLINK_NOFOLLOW) == 0)
        return S_ISREG(st.st_mode);
    return errno == ENOENT;
}

static bool write_all(int fd, const unsigned char *data, size_t size)
{
    while (size) {
        ssize_t n = write(fd, data, size);

        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0)
            return false;
        data += n;
        size -= n;
    }
    return true;
}

static void upload_frame(struct controller *s, const char *verb, char **fields,
                         size_t count)
{
    struct operation *op = &s->op;

    if (!strcmp(verb, "DATA") && count == 1) {
        unsigned char data[CHUNK];
        ssize_t size = b64_decode(fields[0], data, sizeof(data));

        if (size <= 0 || (size_t)size > op->total - op->count) {
            fail_operation(s, "Invalid upload chunk or size");
            return;
        }
        if (!write_all(op->fd, data, size)) {
            fail_operation(s, "Cannot write upload");
            return;
        }
        op->count += size;
        op->expires = now_ms() + TRANSFER_MS;
        return;
    }

    if (strcmp(verb, "END") || count || op->count != op->total) {
        fail_operation(s, "Incomplete upload");
        return;
    }
    if (!writable_destination(s->root, op->name) || fchmod(op->fd, 0755) ||
        renameat(s->root, op->temp, s->root, op->name)) {
        fail_operation(s, "Cannot publish upload");
        return;
    }
    op->temp[0] = '\0';
    reply(s, op->id, "OK", NULL);
    clear_operation(s);
}

static int open_regular(int root, const char *name, struct stat *st)
{
    int fd = openat(root, name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);

    if (fd >= 0 && (fstat(fd, st) || !S_ISREG(st->st_mode))) {
        close(fd);
        return -1;
    }
    return fd;
}

static uint32_t file_crc32(uint32_t crc, const unsigned char *data, size_t size)
{
    static uint32_t table[256];
    static bool initialized;

    if (!initialized) {
        for (unsigned int i = 0; i < 256; i++) {
            uint32_t value = i;

            for (unsigned int bit = 0; bit < 8; bit++)
                value = (value >> 1) ^ ((value & 1) ? 0xedb88320U : 0);
            table[i] = value;
        }
        initialized = true;
    }
    crc ^= UINT32_MAX;
    while (size--)
        crc = table[(crc ^ *data++) & 0xff] ^ (crc >> 8);
    return crc ^ UINT32_MAX;
}

static bool file_checksum(int fd, size_t length, uint32_t *checksum)
{
    unsigned char block[8192];
    uint32_t crc = 0;

    for (size_t offset = 0; offset < length;) {
        size_t count = length - offset;
        ssize_t size = TEMP_FAILURE_RETRY(pread(fd, block,
                    count < sizeof(block) ? count : sizeof(block), offset));

        if (size <= 0)
            return false;
        crc = file_crc32(crc, block, size);
        offset += size;
    }
    *checksum = crc;
    return true;
}

static bool parse_crc32(const char *text, uint32_t *crc)
{
    if (strlen(text) != 8 || strspn(text, "0123456789abcdef") != 8)
        return false;
    *crc = strtoul(text, NULL, 16);
    return true;
}

static void close_file_transfer(struct file_transfer *file)
{
    if (file->fd >= 0)
        close(file->fd);
    *file = (struct file_transfer){.fd = -1};
}

static void file_error(struct controller *s, const char *message)
{
    reply_error(s, s->file.id, message);
    close_file_transfer(&s->file);
}

static void file_ready(struct controller *s, size_t count)
{
    char ready[48];

    snprintf(ready, sizeof(ready), "%zu:%08x", count, s->file.checksum);
    reply(s, s->file.id, "READY", ready);
}

static void start_file_upload(struct controller *s)
{
    struct file_transfer *file = &s->file;
    struct stat st;
    uint32_t name_crc;
    int existing = open_regular(s->root, file->name, &st);

    if (existing >= 0) {
        uint32_t crc;
        bool complete = st.st_size == (off_t)file->total &&
                        file_checksum(existing, file->total, &crc) &&
                        crc == file->expected;

        close(existing);
        if (complete) {
            reply_size(s, file->id, file->total);
            close_file_transfer(file);
        } else {
            file_error(s, "Destination file already exists");
        }
        return;
    }
    if (fstatat(s->root, file->name, &st, AT_SYMLINK_NOFOLLOW) == 0 ||
        errno != ENOENT) {
        file_error(s, "Destination is unavailable");
        return;
    }

    name_crc = file_crc32(0, (const unsigned char *)file->name, strlen(file->name));
    snprintf(file->partial, sizeof(file->partial), ".u2s-upload-%08x-%zu-%08x",
             name_crc, file->total, file->expected);
    file->fd = openat(s->root, file->partial,
                      O_RDWR | O_CREAT | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC, 0600);
    if (file->fd < 0 || fstat(file->fd, &st) || !S_ISREG(st.st_mode) ||
        st.st_uid != geteuid() || st.st_nlink != 1 || (st.st_mode & 0077) ||
        st.st_size < 0 || st.st_size > (off_t)file->total ||
        !file_checksum(file->fd, st.st_size, &file->checksum) ||
        lseek(file->fd, st.st_size, SEEK_SET) < 0) {
        file_error(s, "Cannot open partial upload");
        return;
    }
    file->kind = UPLOAD;
    file->offset = st.st_size;
    file_ready(s, file->offset);
}

static void start_file_transfer(struct controller *s, const char *id, const char *verb,
                                char **fields, size_t count)
{
    struct file_transfer *file = &s->file;
    bool upload = !strcmp(verb, "PUT2");
    size_t required = upload ? 3 : 1;
    struct stat st;

    if (s->root < 0 || file->kind != IDLE || s->op.kind == UPLOAD ||
        s->op.kind == DOWNLOAD || !strcmp(id, s->op.id)) {
        reply_error(s, id, "File transfer unavailable or busy");
        return;
    }
    strcpy(file->id, id);
    file->chunk = CHUNK;
    if (count == required + 1 &&
        parse_length(fields[required], &file->chunk) && file->chunk == LARGE_FILE_CHUNK)
        count--;
    if (count != required || !basename_decode(fields[0], file->name) ||
        (upload && (!parse_length(fields[1], &file->total) ||
                   !parse_crc32(fields[2], &file->expected)))) {
        file_error(s, "Invalid file transfer arguments");
        return;
    }
    if (upload) {
        start_file_upload(s);
    } else {
        file->fd = open_regular(s->root, file->name, &st);
        if (file->fd < 0 || st.st_size < 0 || st.st_size > FILE_CAP ||
            !file_checksum(file->fd, st.st_size, &file->checksum)) {
            file_error(s, "Cannot read file for download");
            return;
        }
        file->kind = DOWNLOAD;
        file->total = st.st_size;
        file_ready(s, file->total);
    }
    if (file->kind != IDLE)
        file->expires = now_ms() + TRANSFER_MS;
}

static void file_upload_frame(struct controller *s, const char *verb,
                               char **fields, size_t count)
{
    struct file_transfer *file = &s->file;

    if (!strcmp(verb, "DATA") && count == 3) {
        unsigned char *data = s->file_block;
        size_t offset;
        uint32_t crc;
        ssize_t size = b64_decode(fields[2], data, file->chunk);

        if (!parse_length(fields[0], &offset) || offset != file->offset ||
            !parse_crc32(fields[1], &crc) || size <= 0 ||
            (size_t)size > file->total - offset || file_crc32(0, data, size) != crc) {
            file_error(s, "Upload offset or chunk checksum mismatch");
            return;
        }
        if (!write_all(file->fd, data, size)) {
            if (ftruncate(file->fd, offset))
                unlinkat(s->root, file->partial, 0);
            file_error(s, "Cannot write upload");
            return;
        }
        file->offset += size;
        file->checksum = file_crc32(file->checksum, data, size);
        return;
    }
    if (!strcmp(verb, "SYNC") && !count) {
        reply_size(s, file->id, file->offset);
        return;
    }
    if (strcmp(verb, "END") || count || file->offset != file->total) {
        file_error(s, "Incomplete upload");
        return;
    }
    if (file->checksum != file->expected) {
        unlinkat(s->root, file->partial, 0);
        file_error(s, "Upload checksum mismatch");
        return;
    }
    if (fsync(file->fd) ||
        renameat2(s->root, file->partial, s->root, file->name, RENAME_NOREPLACE)) {
        file_error(s, "Cannot publish upload");
        return;
    }
    reply_size(s, file->id, file->total);
    close_file_transfer(file);
}

static void file_frame(struct controller *s, const char *verb, char **fields, size_t count)
{
    struct file_transfer *file = &s->file;
    size_t window = file->chunk == CHUNK ? FILE_WINDOW : file->chunk;
    size_t offset, length;

    if (!count && (!strcmp(verb, "CANCEL") ||
                   (file->kind == UPLOAD && !strcmp(verb, "DISCARD")))) {
        if (!strcmp(verb, "DISCARD") && unlinkat(s->root, file->partial, 0)) {
            file_error(s, "Cannot discard partial upload");
            return;
        }
        reply_size(s, file->id, file->offset);
        close_file_transfer(file);
        return;
    }

    file->expires = now_ms() + TRANSFER_MS;
    if (file->kind == UPLOAD) {
        file_upload_frame(s, verb, fields, count);
    } else if (!strcmp(verb, "READ") && count == 2 &&
               parse_length(fields[0], &offset) && parse_length(fields[1], &length) &&
               offset <= file->total && length && length <= window &&
               length <= file->total - offset) {
        file->offset = offset;
        file->end = offset + length;
    } else {
        file_error(s, "Invalid download range");
    }
}

static void stream_file(struct controller *s)
{
    static char payload[LARGE_FILE_LINE];
    struct file_transfer *file = &s->file;
    unsigned char *data = s->file_block;
    size_t length = file->end - file->offset;
    ssize_t size = TEMP_FAILURE_RETRY(pread(file->fd, data,
                            length < file->chunk ? length : file->chunk, file->offset));

    if (size <= 0) {
        file_error(s, "File changed during download");
        return;
    }
    int prefix = snprintf(payload, sizeof(payload), "%zu:%08x:",
                          file->offset, file_crc32(0, data, size));

    b64_encode(data, size, payload + prefix);
    reply(s, file->id, "DATA", payload);
    file->offset += size;
    file->expires = now_ms() + TRANSFER_MS;
    if (file->offset == file->end)
        reply_size(s, file->id, file->offset);
}

static void run_child(int executable, int output, int root, char **argv)
{
    char *const env[] = {"PATH=/bin:/usr/bin", "LANG=C", NULL};
    int input = open("/dev/null", O_RDONLY | O_CLOEXEC);

    if (input < 0 || setpgid(0, 0) || fchdir(root) || dup2(input, STDIN_FILENO) < 0 ||
        dup2(output, STDOUT_FILENO) < 0 || dup2(output, STDERR_FILENO) < 0)
        _exit(126);

    if (setgroups(0, NULL) || setgid(65534) || setuid(65534) ||
        prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) {
        dprintf(STDERR_FILENO, "Cannot drop execution privileges\n");
        _exit(126);
    }

    fexecve(executable, argv, env);
    dprintf(STDERR_FILENO, "Cannot execute: %s\n", strerror(errno));
    _exit(errno == ENOENT ? 127 : 126);
}

static void start_execution(struct controller *s, char **fields, size_t count)
{
    struct operation *op = &s->op;
    char decoded[LINE_CAP];
    char *argv[MAX_ARGS + 2] = {op->name};
    size_t used = 0;
    struct stat st;
    int pipefd[2], executable;

    for (size_t i = 0; i < count; ++i) {
        size_t cap = sizeof(decoded) - used;
        ssize_t n = 0;

        if (!cap) {
            fail_operation(s, "Execution arguments exceed size limit");
            return;
        }
        if (strcmp(fields[i], "-"))
            n = b64_decode(fields[i], (unsigned char *)decoded + used, cap - 1);
        if (n < 0 || memchr(decoded + used, 0, n)) {
            fail_operation(s, "Invalid execution argument");
            return;
        }
        argv[i + 1] = decoded + used;
        decoded[used + n] = '\0';
        used += n + 1;
    }

    executable = open_regular(s->root, op->name, &st);
    if (executable < 0) {
        fail_operation(s, "Cannot open executable");
        return;
    }
    if (pipe2(pipefd, O_CLOEXEC)) {
        close(executable);
        fail_operation(s, "Cannot create execution pipe");
        return;
    }
    if (fcntl(pipefd[0], F_SETFL, O_NONBLOCK) < 0) {
        close(executable);
        close(pipefd[0]);
        close(pipefd[1]);
        fail_operation(s, "Cannot configure execution pipe");
        return;
    }
    op->child = fork();
    if (!op->child)
        run_child(executable, pipefd[1], s->root, argv);
    close(executable);
    close(pipefd[1]);
    op->fd = pipefd[0];
    if (op->child < 0) {
        fail_operation(s, "Cannot start executable");
        return;
    }
    setpgid(op->child, op->child);
    op->kind = EXECUTE;
    op->expires = now_ms() + EXEC_MS;
}

#ifdef ARCH_ROOTFS_PROBE
static bool terminal_dimension(const char *value, unsigned short *dimension)
{
    size_t number;

    if (!parse_length(value, &number) || !number || number > 4096)
        return false;
    *dimension = number;
    return true;
}

static void run_shell_child(struct controller *s, int master, int slave, int status_fd)
{
    int log_fd = open("/dev/kmsg", O_WRONLY | O_CLOEXEC);

    close(master);
    close(s->tty);
    if (s->root >= 0)
        close(s->root);
    explicit_bzero(s->key, sizeof(s->key));
    if (setsid() < 0 || ioctl(slave, TIOCSCTTY, 0) ||
        dup2(slave, STDIN_FILENO) < 0 || dup2(slave, STDOUT_FILENO) < 0 ||
        dup2(slave, STDERR_FILENO) < 0) {
        dprintf(slave, "Cannot configure Arch shell terminal: %s\n", strerror(errno));
        _exit(126);
    }
    if (slave > STDERR_FILENO)
        close(slave);
    int output = log_fd >= 0 ? log_fd : STDERR_FILENO;
    int status = s->system_root ? vp19_arch_live_shell(output) : vp19_arch_rootfs_shell(output);

    if (status >= 0) {
        ssize_t n;

        do {
            n = write(status_fd, "S", 1);
        } while (n < 0 && errno == EINTR);
    }
    _exit(status < 0 ? 1 : status);
}

static void start_shell(struct controller *s, const char *id, char **fields, size_t count)
{
    struct operation *op = &s->op;
    struct winsize window = {0};
    int master, slave = -1, status_pipe[2] = {-1, -1};

    if (count != 2 || !terminal_dimension(fields[0], &window.ws_row) ||
        !terminal_dimension(fields[1], &window.ws_col)) {
        reply_error(s, id, "Expected terminal rows and columns");
        return;
    }

    master = posix_openpt(O_RDWR | O_NOCTTY | O_CLOEXEC | O_NONBLOCK);
    if (master >= 0 && !grantpt(master) && !unlockpt(master))
        slave = ioctl(master, TIOCGPTPEER, O_RDWR | O_NOCTTY | O_CLOEXEC);
    if (slave >= 0 && !ioctl(slave, TIOCSWINSZ, &window) &&
        !pipe2(status_pipe, O_CLOEXEC | O_NONBLOCK)) {
        pid_t child = fork();

        if (!child) {
            close(status_pipe[0]);
            run_shell_child(s, master, slave, status_pipe[1]);
        }
        if (child > 0) {
            close(slave);
            close(status_pipe[1]);
            *op = (struct operation){.kind = SHELL, .fd = master,
                                     .status_fd = status_pipe[0], .child = child};
            strcpy(op->id, id);
            reply(s, id, "READY", NULL);
            return;
        }
    }
    int error = errno;

    if (slave >= 0)
        close(slave);
    if (master >= 0)
        close(master);
    if (status_pipe[0] >= 0) {
        close(status_pipe[0]);
        close(status_pipe[1]);
    }
    reply_error(s, id, strerror(error));
}

static void shell_frame(struct controller *s, const char *verb, char **fields, size_t count)
{
    struct operation *op = &s->op;

    if (!strcmp(verb, "CLOSE") && !count) {
        reply_size(s, op->id, 0);
        clear_operation(s);
        return;
    }
    if (!strcmp(verb, "EXIT") && !count && op->fd >= 0 &&
        op->input_size < sizeof(op->input)) {
        /* The host has already checked the echo of the staged exit line. */
        op->input[op->input_size++] = '\r';
        op->restart_on_exit = true;
        return;
    }
    if (!strcmp(verb, "IN") && count == 1) {
        if (op->fd < 0)
            return;
        ssize_t size = b64_decode(fields[0], op->input + op->input_size,
                                  sizeof(op->input) - op->input_size);

        if (size > 0) {
            op->restart_on_exit = false;
            op->input_size += size;
            return;
        }
    }
    fail_operation(s, "Invalid terminal input or input buffer full");
}

static void write_shell_input(struct controller *s)
{
    struct operation *op = &s->op;
    ssize_t size = write(op->fd, op->input, op->input_size);

    if (size > 0) {
        op->input_size -= size;
        memmove(op->input, op->input + size, op->input_size);
    } else if (size < 0 && errno != EAGAIN && errno != EINTR && errno != EIO) {
        fail_operation(s, "Cannot write to Arch shell terminal");
    }
}
#endif

static void start_operation(struct controller *s, const char *id, const char *verb,
                            char **fields, size_t count)
{
    struct operation *op = &s->op;

    strcpy(op->id, id);
    if (!count || !basename_decode(fields[0], op->name)) {
        fail_operation(s, "Invalid basename");
        return;
    }
    op->expires = now_ms() + TRANSFER_MS;

    if (!strcmp(verb, "PUT")) {
        char temp[sizeof(op->temp)];

        if (count != 2 || !parse_length(fields[1], &op->total) ||
            !writable_destination(s->root, op->name)) {
            fail_operation(s, "Invalid upload size or destination");
            return;
        }
        snprintf(temp, sizeof(temp), ".u2s-upload-%s", id);
        op->fd = openat(s->root, temp, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
        if (op->fd < 0) {
            fail_operation(s, "Cannot create upload");
            return;
        }
        strcpy(op->temp, temp);
        op->kind = UPLOAD;
        reply(s, id, "READY", NULL);
        return;
    }

    if (!strcmp(verb, "GET")) {
        struct stat st;

        if (count != 1) {
            fail_operation(s, "Invalid GET arguments");
            return;
        }
        op->fd = open_regular(s->root, op->name, &st);
        if (op->fd < 0 || st.st_size < 0 || st.st_size > FILE_CAP) {
            fail_operation(s, "Cannot read file");
            return;
        }
        op->total = st.st_size;
        op->kind = DOWNLOAD;
        return;
    }

    start_execution(s, fields + 1, count - 1);
}

static bool valid_id(const char *id)
{
    return id && strlen(id) == 8 && strspn(id, "0123456789abcdef") == 8;
}

static bool check_token(const struct controller *s, const char *encoded)
{
    unsigned char token[TOKEN_CAP];
    ssize_t len = b64_decode(encoded, token, sizeof(token));
    unsigned int diff = 0;

    if (!s->key_len || len < 0 || (size_t)len != s->key_len)
        return false;
    for (size_t i = 0; i < s->key_len; ++i)
        diff |= s->key[i] ^ token[i];
    return diff == 0;
}

static void cancel_panic(struct controller *s)
{
    close(s->panic_fd);
    s->panic_fd = -1;
    s->panic_reply_bytes = 0;
    s->reboot_at = 0;
}

static void schedule_panic(struct controller *s, const char *id)
{
    struct stat st;
    struct statfs fs;
    int fd = open("/proc/sysrq-trigger", O_WRONLY | O_CLOEXEC | O_NOFOLLOW);

    if (fd < 0) {
        reply_error(s, id, "Cannot open kernel panic trigger");
        return;
    }
    if (fstat(fd, &st) || fstatfs(fd, &fs) || fs.f_type != PROC_SUPER_MAGIC ||
        !S_ISREG(st.st_mode) || st.st_uid != 0 || (st.st_mode & 0022)) {
        close(fd);
        reply_error(s, id, "Invalid kernel panic trigger");
        return;
    }
    reply(s, id, "OK", NULL);
    if (s->reconnect) {
        close(fd);
        return;
    }
    s->panic_fd = fd;
    s->panic_reply_bytes = reply_pending(s);
    s->reboot_at = now_ms() + RESTART_DELAY_MS;
}

static void cradle_pet(struct controller *s, const char *id)
{
    int fd = open("/dev/cradle", O_WRONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);

    if (fd < 0) {
        reply_error(s, id, strerror(errno));
        return;
    }

    ssize_t written = TEMP_FAILURE_RETRY(write(fd, "pet\n", 4));
    if (written < 0 && errno == EINVAL) {
        /* The first explicit heartbeat starts the watchdog. */
        written = TEMP_FAILURE_RETRY(write(fd, "arm\n", 4));
        if (written == 4 || (written < 0 && errno == EBUSY))
            written = TEMP_FAILURE_RETRY(write(fd, "pet\n", 4));
    }
    int error = written < 0 ? errno : EIO;

    close(fd);
    if (written == 4)
        reply_size(s, id, 0);
    else
        reply_error(s, id, strerror(error));
}

static void command(struct controller *s)
{
    char *fields[MAX_ARGS + 1], *save, *id, *verb, *field;
    size_t count = 0;
    bool system_control = s->system_root || getpid() == 1;

    if (strncmp(s->line, "U2S/1 ", 6))
        return;
    id = strtok_r(s->line + 6, " ", &save);
    verb = strtok_r(NULL, " ", &save);
    if (!valid_id(id) || !verb)
        return;
    while ((field = strtok_r(NULL, " ", &save))) {
        if (count == sizeof(fields) / sizeof(*fields)) {
            reply_error(s, id, "Too many fields");
            return;
        }
        fields[count++] = field;
    }

    if ((!strcmp(verb, "PING") || !strcmp(verb, "HEARTBEAT")) && !count) {
        s->greeted = true;
        reply(s, id, "OK", "PONG");
        return;
    }
    if (!strcmp(verb, "CAPS") && !count) {
        reply(s, id, "OK", system_control ? U2S_FEATURES : U2S_FILE_FEATURE);
        return;
    }
    if (!strcmp(verb, "VERSION") && !count) {
        struct utsname kernel;
        char encoded[4 * ((sizeof(kernel.release) + 2) / 3) + 1];

        if (uname(&kernel) < 0) {
            reply_error(s, id, "Cannot read kernel version");
            return;
        }
        b64_encode((const unsigned char *)kernel.release, strlen(kernel.release), encoded);
        reply(s, id, "OK", encoded);
        return;
    }
    if (!strcmp(verb, "AUTH")) {
        s->authenticated = count == 1 && check_token(s, fields[0]);
        if (s->authenticated) {
            reply(s, id, "OK", NULL);
        } else {
            clear_operation(s);
            close_file_transfer(&s->file);
            reply_error(s, id, "Authentication failed");
        }
        return;
    }
    if (!s->authenticated) {
        reply_error(s, id, "Authentication required");
        return;
    }
    if (s->reboot_at) {
        reply_error(s, id, "Restart scheduled");
        return;
    }
    /* These two system controls do not use the Shell/file operation slot. */
    if (system_control && !strcmp(verb, "EXEC") && count &&
        !strcmp(fields[0], "Y3JhZGxlY3Rs")) { /* cradlectl */
        if (count == 2 && !strcmp(fields[1], "cGV0")) /* pet */
            cradle_pet(s, id);
        else
            reply_error(s, id, "Expected cradlectl pet");
        return;
    }
    if (system_control && !strcmp(verb, "REBOOT") && !count) {
        reply(s, id, "OK", NULL);
        s->reboot_at = now_ms() + RESTART_DELAY_MS;
        return;
    }
    if (s->file.kind != IDLE && !strcmp(id, s->file.id)) {
        file_frame(s, verb, fields, count);
        return;
    }
    if (!strcmp(verb, "PUT2") || !strcmp(verb, "GET2")) {
        start_file_transfer(s, id, verb, fields, count);
        return;
    }
    if (s->op.kind != IDLE) {
        if (s->op.kind == UPLOAD && !strcmp(id, s->op.id))
            upload_frame(s, verb, fields, count);
#ifdef ARCH_ROOTFS_PROBE
        else if (s->op.kind == SHELL && !strcmp(id, s->op.id))
            shell_frame(s, verb, fields, count);
#endif
        else
            reply_error(s, id, "Another operation is active");
        return;
    }
    if (!strcmp(verb, "PANIC") && !count && system_control) {
        schedule_panic(s, id);
        return;
    }
#ifdef ARCH_ROOTFS_PROBE
    if (!strcmp(verb, "SHELL") && system_control) {
        start_shell(s, id, fields, count);
        return;
    }
#endif
    if (!strcmp(verb, "PUT") || !strcmp(verb, "GET") || !strcmp(verb, "EXEC")) {
        if (s->file.kind != IDLE && strcmp(verb, "EXEC")) {
            reply_error(s, id, "Another file transfer is active");
            return;
        }
        if (s->root >= 0)
            start_operation(s, id, verb, fields, count);
        else
            reply_error(s, id, "Test directory unavailable");
        return;
    }
    reply_error(s, id, "Unsupported command or arguments");
}

static void consume(struct controller *s, const char *input, size_t size)
{
    for (size_t i = 0; i < size; ++i) {
        unsigned char ch = input[i];

        if (ch == '\n') {
            if (!s->discard_line) {
                if (s->line_len && s->line[s->line_len - 1] == '\r')
                    s->line_len--;
                s->line[s->line_len] = '\0';
                if (!memchr(s->line, '\r', s->line_len))
                    command(s);
            }
            s->line_len = 0;
            s->discard_line = false;
            if (s->reconnect)
                return;
        } else if (!s->discard_line) {
            size_t cap = s->file.kind == UPLOAD && s->file.chunk == LARGE_FILE_CHUNK ?
                         sizeof(s->line) : LINE_CAP;

            if (s->line_len >= cap - 1 ||
                ((ch < ' ' || ch > '~') && ch != '\r'))
                s->discard_line = true;
            else
                s->line[s->line_len++] = ch;
        }
    }
}

static void reap_children(struct operation *op)
{
    int status;
    pid_t pid;

    while ((pid = waitpid(-1, &status, WNOHANG)) > 0) {
        if (pid != op->child)
            continue;
        op->child_done = true;
        op->child_status = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
    }
}

static void stream_output(struct controller *s)
{
    struct operation *op = &s->op;

    if (op->fd >= 0) {
        unsigned char data[CHUNK];
        ssize_t n = read(op->fd, data, sizeof(data));

        if (n < 0 && (errno == EAGAIN || errno == EINTR))
            return;
        if (n < 0 && !(op->kind == SHELL && errno == EIO)) {
            fail_operation(s, "Cannot read output");
            return;
        }
        if (n > 0) {
            char encoded[CHUNK / 3 * 4 + 1];
            size_t limit = op->kind == DOWNLOAD ? op->total : EXEC_CAP;

            if (op->kind != SHELL && (size_t)n > limit - op->count) {
                fail_operation(s, "Output exceeds size limit");
                return;
            }
            if (op->kind != SHELL)
                op->count += n;
            if (op->kind == DOWNLOAD)
                op->expires = now_ms() + TRANSFER_MS;
            b64_encode(data, n, encoded);
            reply(s, op->id, "DATA", encoded);
            return;
        }
        close(op->fd);
        op->fd = -1;
    }

    if (op->kind == DOWNLOAD) {
        if (op->count == op->total)
            reply_size(s, op->id, op->count);
        else
            reply_error(s, op->id, "File changed during read");
    } else if (op->child_done) {
        char marker;

        if (op->kind == SHELL && (read(op->status_fd, &marker, 1) != 1 || marker != 'S')) {
            reply_error(s, op->id, "Arch shell did not start or did not clean up successfully");
        } else {
            reply_size(s, op->id, op->child_status);
            if (op->restart_on_exit && !s->reboot_at && !s->reconnect)
                s->reboot_at = now_ms() + RESTART_DELAY_MS;
        }
    } else {
        return;
    }
    clear_operation(s);
}

static void flush_reply(struct controller *s)
{
    ssize_t n = write(s->tty, s->reply + s->reply_head, reply_pending(s));

    if (n > 0) {
        if ((size_t)n >= s->panic_reply_bytes)
            s->panic_reply_bytes = 0;
        else
            s->panic_reply_bytes -= n;
        s->reply_head += n;
        if (s->reply_head == s->reply_tail)
            s->reply_head = s->reply_tail = 0;
    } else if (!n || (errno != EAGAIN && errno != EINTR)) {
        s->reconnect = true;
    }
}

static int open_channel(const char *path)
{
    struct termios config;
    int fd = open(path, O_RDWR | O_NOCTTY | O_NONBLOCK | O_CLOEXEC);

    if (fd < 0 || !isatty(fd))
        return fd;
    if (tcgetattr(fd, &config) == 0) {
        cfmakeraw(&config);
        config.c_cflag |= CLOCAL | CREAD;
        if (tcsetattr(fd, TCSANOW, &config) == 0)
            return fd;
    }
    close(fd);
    return -1;
}

static void disconnect(struct controller *s)
{
    clear_operation(s);
    close_file_transfer(&s->file);
    if (s->panic_reply_bytes)
        cancel_panic(s);
    close(s->tty);
    s->tty = -1;
    s->authenticated = false;
    s->greeted = false;
    s->reconnect = false;
    s->line_len = 0;
    s->discard_line = false;
    s->reply_head = s->reply_tail = 0;
}

static void perform_restart(struct controller *s)
{
    sync();
    if (s->panic_fd >= 0) {
        ssize_t n;

        do {
            n = write(s->panic_fd, "c", 1);
        } while (n < 0 && errno == EINTR);
        if (n < 0)
            perror("u2s: trigger kernel panic");
        else
            fprintf(stderr, "u2s: kernel panic trigger returned unexpectedly\n");
        cancel_panic(s);
    } else {
        if (reboot(RB_AUTOBOOT) < 0)
            perror("u2s: reboot");
        s->reboot_at = 0;
    }
}

static void loop(struct controller *s)
{
    uint64_t next_attach = 0, next_greeting = 0;

    while (!stopped) {
        uint64_t now = now_ms();
        struct operation *op = &s->op;
        struct pollfd fds[2];

        reap_children(op);
        if (s->reboot_at && now >= s->reboot_at) {
            bool expired = now >= s->reboot_at + REPLY_DRAIN_MS;

            if (s->panic_reply_bytes && expired) {
                /* Discard a partial or unsent PANIC ACK rather than crash unacknowledged. */
                disconnect(s);
                next_attach = now + 1000;
            } else if (!s->panic_reply_bytes &&
                       (s->panic_fd >= 0 || !reply_pending(s) || expired)) {
                perform_restart(s);
            }
        }
        if (s->tty < 0 && now >= next_attach) {
            s->tty = open_channel(s->tty_path);
            next_attach = now + 1000;
            next_greeting = now;
        }
        if (s->tty >= 0 && now >= next_greeting && !reply_pending(s)) {
#ifdef ARCH_ROOTFS_PROBE
            if (s->system_root && s->key_len && op->kind == IDLE && !s->reboot_at)
                reply(s, "00000000", "READY", "U2SSHELLREADY," U2S_FEATURES);
#endif
            if (!s->greeted)
                reply(s, "00000000", "OK", "PONG");
            next_greeting = now + GREETING_MS;
        }
        if (op->expires && now >= op->expires)
            fail_operation(s, "Operation timed out");
        if (s->file.expires && now >= s->file.expires)
            file_error(s, "File transfer timed out");

        size_t pending = reply_pending(s);
        bool process = op->kind == EXECUTE || op->kind == SHELL;
        bool stream = pending <= REPLY_WATERMARK;
        bool download = s->file.kind == DOWNLOAD && s->file.offset < s->file.end;

        fds[0] = (struct pollfd){.fd = s->tty, .events = POLLIN | (pending ? POLLOUT : 0)};
        fds[1] = (struct pollfd){
            .fd = process && (stream || op->input_size) ? op->fd : -1,
            .events = (stream ? POLLIN : 0) | (op->input_size ? POLLOUT : 0),
        };
        if (poll(fds, 2, stream && (op->kind == DOWNLOAD || download) && s->tty >= 0 ? 0 : 100) < 0)
            continue;

        if (fds[0].revents & POLLOUT)
            flush_reply(s);
        if (fds[0].revents & POLLIN) {
            char data[LINE_CAP];
            ssize_t n = read(s->tty, data, sizeof(data));

            if (n > 0)
                consume(s, data, n);
            else if (!n || (errno != EAGAIN && errno != EINTR))
                s->reconnect = true;
        }
        if (s->reconnect || (fds[0].revents & (POLLERR | POLLHUP | POLLNVAL))) {
            disconnect(s);
            next_attach = now_ms() + 1000;
            continue;
        }
#ifdef ARCH_ROOTFS_PROBE
        if (op->kind == SHELL && op->fd == fds[1].fd && (fds[1].revents & POLLOUT))
            write_shell_input(s);
#endif
        if (s->tty >= 0 && reply_pending(s) <= REPLY_WATERMARK &&
            (op->kind == DOWNLOAD ||
             ((op->kind == EXECUTE || op->kind == SHELL) &&
              (op->fd < 0 || (fds[1].fd == op->fd && fds[1].revents)))))
            stream_output(s);
        if (s->tty >= 0 && reply_pending(s) <= REPLY_WATERMARK &&
            s->file.kind == DOWNLOAD && s->file.offset < s->file.end)
            stream_file(s);
    }
}

static void load_key(struct controller *s, const char *path)
{
    char encoded[180];
    FILE *file = fopen(path, "re");

    if (!file) {
        perror("u2s: open key");
        return;
    }

    size_t len = fread(encoded, 1, sizeof(encoded) - 1, file);
    bool complete = feof(file) && !ferror(file);

    fclose(file);
    while (len && (encoded[len - 1] == '\n' || encoded[len - 1] == '\r'))
        len--;
    encoded[len] = '\0';

    ssize_t size = complete && !memchr(encoded, 0, len)
                       ? b64_decode(encoded, s->key, sizeof(s->key)) : -1;

    memset(encoded, 0, sizeof(encoded));
    if (size < 16) {
        fprintf(stderr, "u2s: invalid key, expected canonical base64 of at least 16 bytes\n");
        return;
    }
    s->key_len = size;
}

static void mount_fs(const char *source, const char *target, const char *type,
                     unsigned long flags, const char *options)
{
    if (mkdir(target, 0755) && errno != EEXIST)
        perror(target);
    if (mount(source, target, type, flags, options) && errno != EBUSY)
        perror(target);
}

static void load_cmdline_tty(struct controller *s, char *path, size_t cap)
{
    char command_line[4096], *token, *save;
    FILE *file = fopen("/proc/cmdline", "re");

    if (!file)
        return;
    if (!fgets(command_line, sizeof(command_line), file))
        command_line[0] = '\0';
    fclose(file);
    for (token = strtok_r(command_line, " \t\n", &save); token;
         token = strtok_r(NULL, " \t\n", &save)) {
        if (!strncmp(token, "u2s.tty=", 8) && token[8]) {
            const char *tty = token + 8;
            int len = snprintf(path, cap, "%s%s", *tty == '/' ? "" : "/dev/", tty);

            if (len > 0 && (size_t)len < cap)
                s->tty_path = path;
            return;
        }
    }
}

static int open_root(const char *path)
{
    struct stat st;

    if (mkdir(path, 0755) && errno != EEXIST)
        return -1;
    int fd = open(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);

    if (fd >= 0 && (fstat(fd, &st) || st.st_uid != 0 || (st.st_mode & 0022))) {
        close(fd);
        errno = EPERM;
        return -1;
    }
    return fd;
}

int main(int argc, char *argv[])
{
    static struct controller s;
    const char *key_path = "/etc/u2s-control.key";
    char cmdline_tty[256];

    s.tty_path = "/dev/u2s";
    s.root_path = "/run/u2s-test";
    s.tty = s.root = s.panic_fd = s.op.fd = s.file.fd = -1;
    umask(022);
    if (getpid() == 1) {
        mount_fs("proc", "/proc", "proc", MS_NOSUID | MS_NODEV | MS_NOEXEC, NULL);
        mount_fs("sysfs", "/sys", "sysfs", MS_NOSUID | MS_NODEV | MS_NOEXEC, NULL);
        mount_fs("devtmpfs", "/dev", "devtmpfs", MS_NOSUID, "mode=0755");
#ifdef ARCH_ROOTFS_PROBE
        mount_fs("devpts", "/dev/pts", "devpts", MS_NOSUID | MS_NOEXEC,
                 "mode=0600,ptmxmode=0666");
#endif
        mount_fs("tmpfs", "/run", "tmpfs", MS_NOSUID | MS_NODEV, "mode=0755,size=64M");
        load_cmdline_tty(&s, cmdline_tty, sizeof(cmdline_tty));
    } else {
        signal(SIGTERM, stop);
        signal(SIGINT, stop);
    }

    for (int i = 1; i < argc; ++i) {
        const char *opt = argv[i];

#ifdef ARCH_BOOT_SYSTEMD
        if (!strcmp(opt, "--arch-root") && !geteuid() && getpid() != 1) {
            s.system_root = true;
            key_path = "/run/vp19-u2s/control.key";
            load_cmdline_tty(&s, cmdline_tty, sizeof(cmdline_tty));
            continue;
        }
#endif
        if (i + 1 < argc) {
            if (!strcmp(opt, "--tty")) {
                s.tty_path = argv[++i];
                continue;
            }
            if (!strcmp(opt, "--key")) {
                key_path = argv[++i];
                continue;
            }
            if (!strcmp(opt, "--workdir")) {
                s.root_path = argv[++i];
                continue;
            }
        }
        fprintf(stderr, "Usage: %s [--tty PATH] [--key PATH] [--workdir PATH]\n", argv[0]);
        return 2;
    }

#ifdef ARCH_BOOT_SYSTEMD
    if (getpid() == 1) {
        int log_fd = open("/dev/kmsg", O_WRONLY | O_CLOEXEC);

        s.system_root = vp19_arch_boot_systemd(key_path, log_fd >= 0 ? log_fd : STDERR_FILENO);
        if (log_fd >= 0)
            close(log_fd);
        if (s.system_root)
            key_path = "/run/vp19-u2s/control.key";
    }
#endif

    load_key(&s, key_path);
    s.root = open_root(s.root_path);
    if (s.root < 0)
        perror("u2s: open test directory");
#ifdef ARCH_ROOTFS_PROBE
    if (getpid() == 1 && !s.system_root) {
        pid_t child = fork();

        if (child < 0)
            perror("u2s: fork Arch rootfs probe");
        if (child == 0) {
            if (s.root >= 0)
                close(s.root);
            int log_fd = open("/dev/kmsg", O_WRONLY | O_CLOEXEC);

            _exit(vp19_arch_rootfs_probe(log_fd >= 0 ? log_fd : STDERR_FILENO));
        }
    }
#endif
    loop(&s);
    if (s.tty >= 0)
        disconnect(&s);
    if (s.panic_fd >= 0)
        cancel_panic(&s);
    return 0;
}
