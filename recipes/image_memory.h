/* The memory of the starting image, made cheap to start from (image_memory.c). */
#ifndef WASIVERSE_IMAGE_MEMORY_H
#define WASIVERSE_IMAGE_MEMORY_H

/* Make what the interpreter holds immortal, but for what a program can put its own objects into, and
 * take it all out of the collector's way. -1 with no memory for it. */
int keep_image_objects(void);

/* Fill the small free blocks between the image's objects, so a run's own go side by side after
 * them. The last thing done to the heap. */
void fill_image_holes(void);

#endif
