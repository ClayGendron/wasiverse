/* The finalizers of what a call made, run at its end (finalizers.c). */
#ifndef WASIVERSE_FINALIZERS_H
#define WASIVERSE_FINALIZERS_H

#include <Python.h>

/* Take what the finalizing needs, as the interpreter starts: 0, or -1 with an exception set. */
int finalizers_ready(void);

/* _finalize(names): run the finalizer of every object the call made, those that the dict `names`
 * holds first. */
PyObject *finalize_made(PyObject *module, PyObject *names);

#endif
