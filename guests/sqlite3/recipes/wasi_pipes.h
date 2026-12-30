/* WASI's stdio.h declares no pipes, and the shell opens one where it runs several scripts, whatever
 * SQLITE_OMIT_POPEN says. These are the two functions that wasi_stubs.c defines. They name FILE by
 * its struct, so that the shell's own source still chooses what its system headers declare. */
struct _IO_FILE;
struct _IO_FILE *popen(const char *cmd, const char *mode);
int pclose(struct _IO_FILE *fp);
