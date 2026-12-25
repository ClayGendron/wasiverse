#include <errno.h>
#include <stdio.h>
#include <sys/types.h>

#include "wasi_pipes.h"

int system(const char *cmd) {
    (void)cmd;
    fputs("sqlite3: .shell/.system is not available in the sandbox\n", stderr);
    errno = ENOSYS;
    return -1;
}

FILE *popen(const char *cmd, const char *mode) {
    (void)cmd;
    (void)mode;
    fputs("sqlite3: command pipes are not available in the sandbox\n", stderr);
    errno = ENOSYS;
    return NULL;
}

int pclose(FILE *fp) {
    (void)fp;
    errno = ENOSYS;
    return -1;
}

uid_t geteuid(void) {
    return 0;
}

int fchown(int fd, uid_t owner, gid_t group) {
    (void)fd;
    (void)owner;
    (void)group;
    return 0;
}
