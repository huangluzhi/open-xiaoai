/* Follow LX06 speech events across truncated, split and replaced files.
 * Only local voice-control candidates reach the shell's exact phrase filter.
 * No network, persistent log, or command execution in this helper.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/inotify.h>
#include <sys/stat.h>
#include <unistd.h>

struct cursor {
    ino_t inode;
    off_t offset;
    off_t size;
    struct timespec time;
    char suffix[96];
    size_t suffix_length;
};

static int replaced_prefix(int file, const struct cursor *cursor) {
    char last[sizeof(cursor->suffix)];
    if (!cursor->suffix_length) return 0;
    ssize_t length = pread(file, last, cursor->suffix_length,
                           cursor->offset - (off_t)cursor->suffix_length);
    return length != (ssize_t)cursor->suffix_length ||
           memcmp(cursor->suffix, last, cursor->suffix_length) != 0;
}

static int update(const char *path, struct cursor *cursor, int first) {
    int file = open(path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (file < 0) {
        if (errno != ENOENT) return -1;
        *cursor = (struct cursor){0};
        return 0;
    }
    struct stat info;
    if (fstat(file, &info) < 0 || !S_ISREG(info.st_mode)) {
        close(file);
        return -1;
    }
    int same_file = cursor->inode == info.st_ino;
    if (!first && same_file && cursor->size == info.st_size &&
        cursor->time.tv_sec == info.st_mtim.tv_sec &&
        cursor->time.tv_nsec == info.st_mtim.tv_nsec && !replaced_prefix(file, cursor)) {
        close(file);
        return 0;
    }
    if (first) {
        cursor->offset = info.st_size;
    } else if (!same_file || info.st_size <= cursor->size || replaced_prefix(file, cursor)) {
        cursor->offset = 0;
    }
    cursor->inode = info.st_ino;
    cursor->size = info.st_size;
    cursor->time = info.st_mtim;
    FILE *stream = fdopen(file, "r");
    if (!stream) {
        close(file);
        return -1;
    }
    if (fseeko(stream, cursor->offset, SEEK_SET) < 0) {
        fclose(stream);
        return -1;
    }
    char *line = NULL;
    size_t capacity = 0;
    while (cursor->offset < info.st_size) {
        ssize_t count = getline(&line, &capacity, stream);
        if (count <= 0 || line[count - 1] != '\n') break;
        cursor->offset += count;
        if (strstr(line, "RecognizeResult") && strstr(line, "双子对话")) {
            fputs(line, stdout);
            fflush(stdout);
        }
    }
    free(line);
    cursor->suffix_length = cursor->offset > (off_t)sizeof(cursor->suffix)
                            ? sizeof(cursor->suffix) : (size_t)cursor->offset;
    ssize_t saved = pread(file, cursor->suffix, cursor->suffix_length,
                          cursor->offset - (off_t)cursor->suffix_length);
    if (saved != (ssize_t)cursor->suffix_length) cursor->suffix_length = 0;
    fclose(stream);
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 2) return 2;
    char *directory = strdup(argv[1]);
    if (!directory) return 1;
    char *slash = strrchr(directory, '/');
    if (!slash || slash == directory) return 2;
    *slash = '\0';
    const char *name = strrchr(argv[1], '/') + 1;
    int events = inotify_init1(IN_CLOEXEC);
    if (events < 0) return 1;
    struct cursor cursor = {0};
    int first = 1;
    const unsigned watch = IN_CREATE | IN_MOVED_TO | IN_DELETE | IN_MOVED_FROM |
                          IN_MODIFY | IN_CLOSE_WRITE | IN_DELETE_SELF | IN_MOVE_SELF;
    for (;;) {
        int selected = inotify_add_watch(events, directory, watch);
        if (selected < 0) {
            if (errno != ENOENT) return 1;
            first = 0;
            usleep(100000);
            continue;
        }
        if (update(argv[1], &cursor, first) < 0) return 1;
        first = 0;
        int reopen = 0;
        while (!reopen) {
            _Alignas(struct inotify_event) char buffer[4096];
            ssize_t count = read(events, buffer, sizeof(buffer));
            if (count < 0 && errno == EINTR) continue;
            if (count <= 0) return 1;
            int changed = 0;
            for (ssize_t pos = 0; pos < count;) {
                const struct inotify_event *event = (const struct inotify_event *)(buffer + pos);
                pos += sizeof(*event) + event->len;
                if (event->mask & IN_Q_OVERFLOW) changed = 1;
                if (event->wd != selected) continue;
                if (event->mask & (IN_DELETE_SELF | IN_MOVE_SELF | IN_IGNORED)) reopen = 1;
                if (event->len && strcmp(event->name, name) == 0) changed = 1;
            }
            if (changed && update(argv[1], &cursor, 0) < 0) return 1;
        }
        inotify_rm_watch(events, selected);
    }
}
