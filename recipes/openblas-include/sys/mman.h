/* A stand-in for <sys/mman.h> whose mmap() always fails, so that OpenBLAS takes its work buffer of
 * 16 MiB from malloc, the next way it knows. wasi-libc's mmap is malloc and then a write of zeros
 * over every byte. Each run that multiplied two matrices spent 3 ms on it and held all 16 MiB,
 * where it now holds the pages its matrices fill. OpenBLAS writes a page before it reads it. Only
 * step 38 puts this folder on the include path. */
#include_next <sys/mman.h>
#define mmap(...) MAP_FAILED
