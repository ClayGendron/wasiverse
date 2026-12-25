/* The memory of the starting image, made cheap to start from.
 *
 * Every run starts from one image of the interpreter's memory. The runs share its pages until they
 * write to them, and the first write to a page makes a copy of it, which costs a run more than most
 * of the code it runs. Two things write all over the image with nothing to show for it. A count of
 * references goes up and down each time an object is used, and a new object goes into whichever
 * small hole an old one left.
 *
 * So most of the image's own objects are made immortal: CPython leaves the count of such an object
 * alone. They live as long as the instance anyway, since the host throws it away whole. And the
 * holes are filled before the image is taken, so what a run makes lies together, on pages of its
 * own.
 *
 * This is for the image the build makes. A caller's snapshot holds a program's own objects, whose
 * finalizers wait for their last reference.
 */
#include <Python.h>
#include <stdint.h>
#include <stdlib.h>

#include "pycore_code.h"
#include "pycore_gc.h"
#include "pycore_interp.h"
#include "pycore_obmalloc.h"
#include "pycore_object.h"
#include "pycore_pystate.h"

#include "image_memory.h"

static int keep(PyObject *op, void *unused);

/* Whether an object may live for good. A program can put its own objects into a list, a dict, or an
 * instance of a class, and can then let go of it, as it does when it puts a new list where an old
 * one was. Such an object keeps its count, or what the program put into it would never go either.
 * So only these are made immortal: what holds no object, what cannot be changed, and what modules
 * and classes are made of. A type the collector does not know holds no object, but for one made as
 * a module was imported, such as the link of a full `lru_cache`, which is used again. */
static int
may_live_for_good(PyObject *op)
{
    PyTypeObject *type = Py_TYPE(op);
    return (!PyType_IS_GC(type) && !PyType_HasFeature(type, Py_TPFLAGS_HEAPTYPE)) ||
           type == &PyTuple_Type || type == &PyFrozenSet_Type ||
           PyModule_Check(op) || PyType_Check(op) || type == &PyFunction_Type ||
           type == &PyCFunction_Type || type == &PyMethodDescr_Type ||
           type == &PyClassMethodDescr_Type || type == &PyWrapperDescr_Type ||
           type == &PyGetSetDescr_Type || type == &PyMemberDescr_Type ||
           type == &PyProperty_Type || type == &PyStaticMethod_Type ||
           type == &PyClassMethod_Type || type == &PyDictProxy_Type;
}

static void
set_immortal(PyObject *op)
{
    if (!_Py_IsImmortal(op) && may_live_for_good(op)) {
        _Py_SetImmortalUntracked(op);
    }
}

/* The names of a module or of a class go when it goes, and those of the image never do. */
static void
keep_names(PyObject *names)
{
    if (names != NULL) {
        _Py_SetImmortalUntracked(names);
    }
}

static void
keep_what_it_holds(PyObject *op)
{
    if (PyCode_Check(op)) {
        /* A code object tells the collector nothing. */
        PyCodeObject *code = (PyCodeObject *)op;
        PyObject *parts[] = {
            code->co_consts, code->co_names, code->co_exceptiontable, code->co_localsplusnames,
            code->co_localspluskinds, code->co_filename, code->co_name, code->co_qualname,
            code->co_linetable,
        };
        for (size_t i = 0; i < Py_ARRAY_LENGTH(parts); i++) {
            if (parts[i] != NULL) {
                keep(parts[i], NULL);
            }
        }
        return;
    }
    if (PyDict_Check(op)) {
        /* Nor does a dict of its keys, when all are strings. */
        PyObject *key;
        Py_ssize_t at = 0;
        while (PyDict_Next(op, &at, &key, NULL)) {
            keep(key, NULL);
        }
    }
    if (PyObject_IS_GC(op) && Py_TYPE(op)->tp_traverse != NULL) {
        Py_TYPE(op)->tp_traverse(op, keep, NULL);
    }
}

/* One object that another holds. What the collector tracks is visited by itself, so only the rest
 * is followed from here, and the calls go no deeper than such objects nest. */
static int
keep(PyObject *op, void *unused)
{
    if (!_Py_IsImmortal(op)) {
        set_immortal(op);
        if (PyCode_Check(op) || (PyObject_IS_GC(op) && !_PyObject_GC_IS_TRACKED(op))) {
            keep_what_it_holds(op);
        }
    }
    return 0;
}

static int
keep_tracked(PyObject *op, void *unused)
{
    set_immortal(op);
    if (PyModule_Check(op)) {
        keep_names(PyModule_GetDict(op));
    } else if (PyType_Check(op)) {
        keep_names(((PyTypeObject *)op)->tp_dict);
    }
    keep_what_it_holds(op);
    return 1;
}

int
keep_image_objects(void)
{
    PyGC_Collect();
    PyUnstable_GC_VisitObjects(keep_tracked, NULL);
    _PyGC_Freeze(_PyInterpreterState_GET());
    PyGC_Collect(); /* nothing is left to look at: this empties the lists of free objects */
    return PyErr_Occurred() ? -1 : 0;
}

/* A hole up to SMALL is filled for good. Larger ones, up to LARGE, hold pages of their own, so they
 * are only kept out of the way meanwhile, and a run may have them. */
#define SMALL ((size_t)4096)
#define LARGE ((size_t)256 * 1024)
#define STEP 8

void
fill_image_holes(void)
{
    /* Python's own blocks: until one is the first of a pool no older pool of its size has room. */
    for (size_t size = STEP; size <= SMALL_REQUEST_THRESHOLD; size += STEP) {
        char *block;
        while ((block = PyObject_Malloc(size)) != NULL) {
            poolp pool = (poolp)_Py_ALIGN_DOWN(block, POOL_SIZE);
            if (pool->ref.count == 1) {
                PyObject_Free(block);
                break;
            }
        }
    }
    /* The C library's: until one comes from the end of the heap, which a large block marks. */
    char *end = malloc(LARGE);
    free(end);
    void **held = NULL;
    size_t size = LARGE;
    while (end != NULL && size >= STEP) {
        void **block = malloc(size);
        if (block != NULL && (char *)block < end) {
            if (size > SMALL) {
                *block = held;
                held = block;
            }
            continue;
        }
        free(block);
        size = size > SMALL ? size / 2 : size - STEP;
    }
    while (held != NULL) {
        void **next = *held;
        free(held);
        held = next;
    }
}
