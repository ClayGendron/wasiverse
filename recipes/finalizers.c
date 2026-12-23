/* The finalizers of what a call made, run at its end.
 *
 * CPython finalizes what a program leaves by emptying every module and collecting what that sets
 * free, which is most of what a small run costs. The host throws the whole instance away right
 * after, so here the finalizers are called on the objects where they are, and nothing is taken
 * apart. A finalizer thus finds every global, module, and import that its code uses. The collector
 * calls the finalizers of a cycle in the same way before it frees any of it, and marks each object,
 * so that none is finalized twice.
 *
 * What matters then is the order. An object goes before the objects it reaches, so a file goes
 * before the one it writes to, and a shelf before its database: the other way round the inner
 * one is closed when the outer one writes its last bytes. Objects that do not reach each other go as
 * CPython has them, those __main__ holds first, in the order of its names, then those of the
 * modules the call imported, the newest module first, then the rest, oldest first. Files that
 * nothing with a finalizer holds go last, so another object's finalizer can still write to them.
 *
 * Only the objects the call made are looked at. Those of a starting image are in the collector's
 * permanent generation.
 */
#include <Python.h>
#include <frameobject.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#include "pycore_gc.h"
#include "pycore_interp.h"
#include "pycore_pystate.h"

#include "finalizers.h"

/* What the walk knows of an object: nothing, that it is to be finalized and was not reached, or
 * FIRST_TREE plus the number of the tree it was reached in. */
enum { UNKNOWN = 0, WAITING = 1, FIRST_TREE = 2 };

typedef struct {
    uint32_t from, to;
} edge;

/* A walk from many roots. Each root starts a tree of what no earlier root reached. A tree's own
 * objects come out in the walk's order, outer before inner. An edge says that a later tree reached
 * an object of an earlier one, so the later one goes first. */
typedef struct {
    PyObject **keys; /* an open table from an object to what the walk knows of it */
    uint32_t *known;
    size_t size, used;
    uintptr_t *stack; /* objects to visit, and with the low bit set, objects just left */
    size_t depth, room;
    PyObject **left; /* the objects to finalize, each tree's in the order the walk left them */
    size_t left_count, waiting;
    uint32_t *starts; /* where each tree begins in `left` */
    size_t trees, trees_room;
    edge *edges;
    size_t edge_count, edges_room;
} walk;

static PyTypeObject *file_type; /* _io._IOBase, taken before any program runs */

/* Room for one more item in a growing array, or -1 with no memory for it. */
static int
grow(void **items, size_t *room, size_t count, size_t size)
{
    if (count < *room) {
        return 0;
    }
    size_t wanted = *room ? *room * 2 : 64;
    void *more = realloc(*items, wanted * size);
    if (more == NULL) {
        return -1;
    }
    *items = more;
    *room = wanted;
    return 0;
}

static size_t
place(const walk *w, PyObject *op)
{
    size_t at = ((uintptr_t)op >> 3) * 2654435769u;
    for (at &= w->size - 1; w->keys[at] != NULL && w->keys[at] != op; at = (at + 1) & (w->size - 1)) {
    }
    return at;
}

/* Where the walk writes what it knows of `op`, or NULL with no memory for it. */
static uint32_t *
known(walk *w, PyObject *op)
{
    if (w->used * 2 >= w->size) {
        walk old = *w;
        w->size = old.size ? old.size * 2 : 512;
        w->keys = calloc(w->size, sizeof *w->keys);
        w->known = calloc(w->size, sizeof *w->known);
        if (w->keys == NULL || w->known == NULL) {
            free(w->keys);
            free(w->known);
            w->size = old.size;
            w->keys = old.keys;
            w->known = old.known;
            return NULL;
        }
        for (size_t i = 0; i < old.size; i++) {
            if (old.keys[i] != NULL) {
                size_t at = place(w, old.keys[i]);
                w->keys[at] = old.keys[i];
                w->known[at] = old.known[i];
            }
        }
        free(old.keys);
        free(old.known);
    }
    size_t at = place(w, op);
    if (w->keys[at] == NULL) {
        w->keys[at] = op;
        w->used++;
    }
    return &w->known[at];
}

static int
push(walk *w, uintptr_t item)
{
    if (grow((void **)&w->stack, &w->room, w->depth, sizeof *w->stack) < 0) {
        return -1;
    }
    w->stack[w->depth++] = item;
    return 0;
}

/* One object another refers to. A class, a module, and a frame reach every global of the code
 * beside them, so all objects would reach each other through them, and none is followed. */
static int
reach(PyObject *op, void *arg)
{
    if (op == NULL || !PyObject_IS_GC(op) || !_PyObject_GC_IS_TRACKED(op) || PyType_Check(op)
        || PyModule_Check(op) || PyFrame_Check(op) || PyTraceBack_Check(op)) {
        return 0;
    }
    return push(arg, (uintptr_t)op);
}

/* What `op` refers to. Of a function, that is what it closes over and its defaults, and not its
 * globals. */
static int
reach_from(walk *w, PyObject *op)
{
    if (PyFunction_Check(op)) {
        PyFunctionObject *f = (PyFunctionObject *)op;
        return reach(f->func_closure, w) || reach(f->func_defaults, w)
                       || reach(f->func_kwdefaults, w) || reach(f->func_dict, w)
                   ? -1
                   : 0;
    }
    traverseproc traverse = Py_TYPE(op)->tp_traverse;
    return traverse != NULL && traverse(op, reach, w) != 0 ? -1 : 0;
}

/* Walk from one root, once nothing is left to find not at all. -1 with no memory for it. */
static int
walk_from(walk *w, PyObject *root)
{
    if (w->waiting == 0) {
        return 0;
    }
    if (grow((void **)&w->starts, &w->trees_room, w->trees, sizeof *w->starts) < 0
        || reach(root, w) < 0) {
        return -1;
    }
    uint32_t tree = FIRST_TREE + (uint32_t)w->trees;
    size_t edges = w->edge_count;
    w->starts[w->trees] = (uint32_t)w->left_count;
    while (w->depth > 0) {
        uintptr_t item = w->stack[--w->depth];
        PyObject *op = (PyObject *)(item & ~(uintptr_t)1);
        if (item & 1) {
            w->left[w->left_count++] = op;
            continue;
        }
        uint32_t *at = known(w, op);
        if (at == NULL) {
            return -1;
        }
        uint32_t was = *at;
        if (was >= FIRST_TREE) {
            if (was != tree) {
                if (grow((void **)&w->edges, &w->edges_room, w->edge_count, sizeof *w->edges) < 0) {
                    return -1;
                }
                w->edges[w->edge_count++] = (edge){tree - FIRST_TREE, was - FIRST_TREE};
            }
            continue;
        }
        *at = tree;
        if (was == WAITING) {
            w->waiting--;
            if (push(w, item | 1) < 0) {
                return -1;
            }
        }
        if (reach_from(w, op) < 0) {
            return -1;
        }
    }
    /* A tree that found nothing and reached no other gives its number to the next. */
    if (w->left_count > w->starts[w->trees] || w->edge_count > edges) {
        w->trees++;
    }
    return 0;
}

static int
walk_values(walk *w, PyObject *names)
{
    Py_ssize_t at = 0;
    PyObject *value;
    while (names != NULL && PyDict_Next(names, &at, NULL, &value)) {
        if (walk_from(w, value) < 0) {
            return -1;
        }
    }
    return 0;
}

/* Put what the walk found into `ordered`, the trees by the edges between them. An edge leads from
 * a later tree to an earlier one, so one pass from the last edge back settles them all. */
static int
arrange(walk *w, PyObject **ordered)
{
    size_t trees = w->trees, count = 0;
    uint32_t *after = calloc(trees ? trees * 4 : 1, sizeof *after); /* each tree's turn */
    if (after == NULL) {
        return -1;
    }
    uint32_t *next = after + trees, *first = next + trees; /* the trees of each turn */
    for (size_t t = 0; t < trees; t++) {
        size_t end = t + 1 < trees ? w->starts[t + 1] : w->left_count;
        int files = 1;
        for (size_t i = w->starts[t]; i < end && files; i++) {
            files = PyObject_TypeCheck(w->left[i], file_type);
        }
        if (w->starts[t] < end) { /* one that found nothing only passes on what reached it */
            after[t] = (uint32_t)(files ? trees + t : t);
        }
    }
    for (size_t e = w->edge_count; e-- > 0;) {
        if (after[w->edges[e].to] < after[w->edges[e].from]) {
            after[w->edges[e].to] = after[w->edges[e].from];
        }
    }
    for (size_t t = 0; t < trees; t++) { /* of one turn, the latest tree goes first */
        next[t] = first[after[t]];
        first[after[t]] = (uint32_t)t + 1;
    }
    for (size_t turn = 0; turn < trees * 2; turn++) {
        for (uint32_t t = first[turn]; t != 0; t = next[t - 1]) {
            size_t end = t < trees ? w->starts[t] : w->left_count;
            for (size_t i = end; i-- > w->starts[t - 1];) {
                ordered[count++] = w->left[i];
            }
        }
    }
    free(after);
    return 0;
}

/* Put `objects` in the order they are finalized in: 0, or -1 with no memory for it, with `objects`
 * as they were. `names` and `modules` are left out when they are NULL and none. */
static int
order(PyObject **objects, size_t count, PyObject *names, PyObject **modules, size_t module_count)
{
    walk w = {.waiting = count, .left = malloc(count * sizeof(PyObject *))};
    int result = w.left == NULL ? -1 : 0;
    for (size_t i = 0; i < count && result == 0; i++) {
        uint32_t *at = known(&w, objects[i]);
        result = at == NULL ? -1 : 0;
        if (at != NULL) {
            *at = WAITING;
        }
    }
    if (result == 0 && names != NULL) {
        result = walk_values(&w, names);
    }
    for (size_t i = module_count; i-- > 0 && result == 0 && w.waiting > 0;) {
        result = walk_values(&w, PyModule_GetDict(modules[i]));
    }
    for (size_t i = 0; i < count && result == 0; i++) {
        result = walk_from(&w, objects[i]);
    }
    if (result == 0) {
        result = arrange(&w, objects);
    }
    free(w.keys);
    free(w.known);
    free(w.stack);
    free(w.left);
    free(w.starts);
    free(w.edges);
    return result;
}

/* The interpreter's own standard streams and the parts they are made of, which stay open to the
 * last: whatever a finalizer prints goes through them. */
typedef struct {
    PyObject *items[9];
    int count;
} streams;

static int
keep_stream(PyObject *op, void *arg)
{
    streams *kept = arg;
    if (op != NULL && kept->count < 9 && PyObject_TypeCheck(op, file_type)) {
        kept->items[kept->count++] = op;
        return Py_TYPE(op)->tp_traverse(op, keep_stream, arg);
    }
    return 0;
}

static int
to_finalize(PyObject *op, const streams *kept)
{
    if (Py_TYPE(op)->tp_finalize == NULL || _PyGC_FINALIZED(op)) {
        return 0;
    }
    for (int i = 0; i < kept->count; i++) {
        if (kept->items[i] == op) {
            return 0;
        }
    }
    return 1;
}

/* Finalize every object the call made that has a finalizer and was not finalized yet: how many
 * there were. With no memory to hold them all, as many as there is memory for. */
static size_t
finalize_once(PyObject *names)
{
    struct _gc_runtime_state *gc = &_PyInterpreterState_GET()->gc;
    streams kept = {.count = 0};
    static const char *const standard[] = {"__stdin__", "__stdout__", "__stderr__"};
    for (int i = 0; i < 3; i++) {
        keep_stream(PySys_GetObject(standard[i]), &kept);
    }
    PyObject **objects = NULL, **modules = NULL;
    size_t count = 0, room = 0, module_count = 0, modules_room = 0;
    for (int g = NUM_GENERATIONS - 1; g >= 0; g--) { /* the oldest objects first */
        PyGC_Head *head = &gc->generations[g].head;
        for (PyGC_Head *at = _PyGCHead_NEXT(head); at != head; at = _PyGCHead_NEXT(at)) {
            PyObject *op = _Py_FROM_GC(at);
            if (to_finalize(op, &kept)) {
                if (grow((void **)&objects, &room, count, sizeof *objects) < 0) {
                    goto found;
                }
                objects[count++] = op;
            }
            else if (PyModule_Check(op)
                     && grow((void **)&modules, &modules_room, module_count, sizeof *modules) == 0) {
                modules[module_count++] = op;
            }
        }
    }
found:
    /* With too little memory for the whole walk, from these objects alone, and then as they are. */
    if (count > 1 && order(objects, count, names, modules, module_count) < 0) {
        (void)order(objects, count, NULL, NULL, 0);
    }
    free(modules);
    for (size_t i = 0; i < count; i++) {
        Py_INCREF(objects[i]);
    }
    for (size_t i = 0; i < count; i++) {
        PyObject_CallFinalizer(objects[i]);
        Py_DECREF(objects[i]);
    }
    free(objects);
    return count;
}

int
finalizers_ready(void)
{
    PyObject *io = PyImport_ImportModule("_io");
    file_type = io != NULL ? (PyTypeObject *)PyObject_GetAttrString(io, "_IOBase") : NULL;
    Py_XDECREF(io);
    return file_type != NULL ? 0 : -1;
}

PyObject *
finalize_made(PyObject *module, PyObject *names)
{
    if (!PyDict_Check(names)) {
        PyErr_SetString(PyExc_TypeError, "the names are a dict");
        return NULL;
    }
    /* A finalizer can make more objects that have one, so it looks again, a few times at most. */
    for (int round = 0; round < 10 && finalize_once(names) > 0; round++) {
    }
    Py_RETURN_NONE;
}
