/* The working folder's plain name, and an empty name that names nothing.
 *
 * WASI preview1 has no working folder. wasi-libc keeps one as text, puts it before every relative
 * name, and differs from Linux in two ways that programs meet:
 *
 *   - chdir("..") adds "/.." to the text. getcwd then gives "/w/a/..", which stops naming a folder
 *     once "a" is removed. A program that removes a tree by entering each folder and leaving it by
 *     ".." is lost there. Here a ".." takes away the name before it, as Linux's getcwd shows it.
 *   - An empty name becomes the working folder's own, so open("") opens a folder and stat("")
 *     finds one. Linux answers ENOENT, and so does this.
 *
 * A name before ".." is taken away only when it is a real folder. Past a link, ".." is the folder
 * above the link's target, which the text does not name, so both are left as they are and the
 * host follows them.
 *
 * The link passes -Wl,--wrap=chdir and -Wl,--wrap=__wasilibc_find_relpath_alloc. Every call of
 * wasi-libc's that takes a path asks the second one which granted folder holds it. */
#include <errno.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include <wasi/version.h>

#if __wasi_sdk_major__ != 34
#error "folders.c reads wasi-libc's working folder as wasi-sdk 34 keeps it; read chdir.c again"
#endif

/* wasi-libc's working folder: "/" at the start, and after a chdir a copy that chdir made. */
extern char *__wasilibc_cwd;

int __real_chdir(const char *path);
int __real___wasilibc_find_relpath_alloc(const char *path, const char **abs, char **relative,
                                         size_t *relative_len, int can_realloc);

/* Whether the first `len` bytes of `path` name a folder and not a link to one. */
static int is_real_folder(char *path, size_t len)
{
    struct stat st;
    int saved = errno;
    char after = path[len];
    path[len] = '\0';
    int found = lstat(path, &st) == 0 && S_ISDIR(st.st_mode);
    path[len] = after;
    errno = saved;
    return found;
}

/* Rewrite the absolute `path` in place with no "." and with each ".." taken away beside the real
 * folder before it. The text only gets shorter. */
static void plain_name(char *path)
{
    size_t out = 0;     /* what is written so far, which ends in no slash */
    size_t in = 0;
    while (path[in] != '\0') {
        while (path[in] == '/')
            in++;
        size_t len = strcspn(path + in, "/");
        const char *name = path + in;
        if (len == 0 || (len == 1 && name[0] == '.')) {
            in += len;
            continue;
        }
        int parent = len == 2 && name[0] == '.' && name[1] == '.';
        if (parent && out == 0) {
            in += len; /* the folder above "/" is "/" */
            continue;
        }
        int after_parent = out >= 3 && memcmp(path + out - 3, "/..", 3) == 0;
        if (parent && !after_parent && is_real_folder(path, out)) {
            while (path[--out] != '/')
                ;
            in += len;
            continue;
        }
        path[out++] = '/';
        memmove(path + out, name, len);
        out += len;
        in += len;
    }
    if (out == 0)
        path[out++] = '/';
    path[out] = '\0';
}

int __wrap_chdir(const char *path);
int __wrap_chdir(const char *path)
{
    if (path[0] == '\0') {
        errno = ENOENT;
        return -1;
    }
    int failed = __real_chdir(path);
    if (failed == 0 && strstr(__wasilibc_cwd, "/.") != NULL)
        plain_name(__wasilibc_cwd);
    return failed;
}

int __wrap___wasilibc_find_relpath_alloc(const char *path, const char **abs, char **relative,
                                         size_t *relative_len, int can_realloc);
int __wrap___wasilibc_find_relpath_alloc(const char *path, const char **abs, char **relative,
                                         size_t *relative_len, int can_realloc)
{
    if (path[0] == '\0') {
        errno = ENOENT;
        return -1;
    }
    return __real___wasilibc_find_relpath_alloc(path, abs, relative, relative_len, can_realloc);
}
