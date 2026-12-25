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
 * one is closed when the outer one writes its last bytes. Files go after all objects they do not
 * reach, since any code can write to a file by its name. The others go as CPython has them where
 * they do not reach each other, those __main__ holds first, in the order of its names, then those
 * of the modules the call imported, the newest module first, then the rest, oldest first.
 *
 * The order takes memory, and a program may have left little. So the files are put in order first,
 * and a small block is kept for that. What is left when the memory runs out goes before them as the
 * collector has it.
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

static PyTypeObject *file_type; /* _io._IOBase, taken before any program runs */

/* What the walk uses once the heap is full: room for the files of any but an odd program. */
static _Alignas(8) char spare[128 * 1024];
static size_t spent;

/* A block of zeros, or NULL with no memory for it. */
static void *
take(size_t size)
{
    void *block = calloc(1, size);
    if (block == NULL && size <= sizeof spare - spent) {
        block = memset(spare + spent, 0, size);
        spent += (size + 7) & ~(size_t)7;
    }
    return block;
}

static void
give(void *block)
{
    if ((char *)block < spare || (char *)block >= spare + sizeof spare) {
        free(block);
    }
}

typedef struct {
    PyObject **items;
    size_t count, room;
} list;

/* Room for one more item in a growing array, or -1 with no memory for it. */
static int
grow(void **items, size_t *room, size_t count, size_t size)
{
    if (count < *room) {
        return 0;
    }
    size_t wanted = *room ? *room * 2 : 64;
    void *more = take(wanted * size);
    if (more == NULL) {
        return -1;
    }
    if (count > 0) {
        memcpy(more, *items, count * size);
    }
    give(*items);
    *items = more;
    *room = wanted;
    return 0;
}

static int
add(list *to, PyObject *op)
{
    if (grow((void **)&to->items, &to->room, to->count, sizeof *to->items) < 0) {
        return -1;
    }
    to->items[to->count++] = op;
    return 0;
}

/* An object to finalize carries the mark that the collector gives the objects of a collection, for
 * as long as it has no place in the order. No collection runs meanwhile. */
static int
is_marked(PyObject *op)
{
    return (_Py_AS_GC(op)->_gc_prev & _PyGC_PREV_MASK_COLLECTING) != 0;
}

static int
add_marked(list *to, PyObject *op)
{
    if (add(to, op) < 0) {
        return -1;
    }
    _Py_AS_GC(op)->_gc_prev |= _PyGC_PREV_MASK_COLLECTING;
    return 0;
}

static void
unmark(const list *of)
{
    for (size_t i = 0; i < of->count; i++) {
        _Py_AS_GC(of->items[i])->_gc_prev &= ~_PyGC_PREV_MASK_COLLECTING;
    }
}

/* Take out of `from` what has its place. */
static void
leave_marked(list *from)
{
    size_t kept = 0;
    for (size_t i = 0; i < from->count; i++) {
        if (is_marked(from->items[i])) {
            from->items[kept++] = from->items[i];
        }
    }
    from->count = kept;
}

/* The walk goes from many roots, and each starts a tree of what no earlier one reached. The files
 * share one tree, which is walked twice. */
enum { NO_TREE = 0, FILES = 1, FILES_AGAIN = 2, FIRST_TREE = 3 };

/* A later tree reached an object of an earlier one, so the later one goes first. */
typedef struct {
    uint32_t from, to;
} edge;

typedef struct {
    PyObject **keys; /* an open table from an object to the tree it was reached in */
    uint32_t *tree;
    size_t size, used;
    uintptr_t *stack; /* objects to visit, and with the low bit set, objects just left */
    size_t depth, room;
    list left; /* the objects to finalize as the walk left them, inner before outer */
    uint32_t *starts; /* where each tree after the files begins in `left` */
    size_t trees, trees_room;
    edge *edges;
    size_t edge_count, edges_room;
} walk;

static size_t
place(const walk *w, PyObject *op)
{
    size_t at = ((uintptr_t)op >> 3) * 2654435769u;
    for (at &= w->size - 1; w->keys[at] != NULL && w->keys[at] != op; at = (at + 1) & (w->size - 1)) {
    }
    return at;
}

static int
enlarge(walk *w)
{
    walk old = *w;
    w->size = old.size ? old.size * 2 : 512;
    w->keys = take(w->size * (sizeof *w->keys + sizeof *w->tree));
    if (w->keys == NULL) {
        w->size = old.size;
        w->keys = old.keys;
        return -1;
    }
    w->tree = (uint32_t *)(w->keys + w->size);
    for (size_t i = 0; i < old.size; i++) {
        if (old.keys[i] != NULL) {
            size_t at = place(w, old.keys[i]);
            w->keys[at] = old.keys[i];
            w->tree[at] = old.tree[i];
        }
    }
    give(old.keys);
    return 0;
}

/* Where the walk keeps the tree of `op`, or NULL with no memory for one it has not met. */
static uint32_t *
tree_of(walk *w, PyObject *op)
{
    size_t at = w->size > 0 ? place(w, op) : 0;
    if (w->size == 0 || w->keys[at] == NULL) {
        if (w->used * 2 >= w->size) {
            if (enlarge(w) < 0) {
                return NULL;
            }
            at = place(w, op);
        }
        w->keys[at] = op;
        w->used++;
    }
    return &w->tree[at];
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
 * beside them, so all objects would reach each other through them, and none is followed, but for
 * one that has a finalizer of its own. */
static int
reach(PyObject *op, void *arg)
{
    if (op == NULL || !PyObject_IS_GC(op) || !_PyObject_GC_IS_TRACKED(op)
        || (Py_TYPE(op)->tp_finalize == NULL
            && (PyType_Check(op) || PyModule_Check(op) || PyFrame_Check(op)
                || PyTraceBack_Check(op)))) {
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

/* Visit what is on the stack and all it reaches, as part of `tree`: 0, or -1 with no memory for
 * it. From a file, an object there is no memory for is passed over. */
static int
visit(walk *w, uint32_t tree)
{
    while (w->depth > 0) {
        uintptr_t item = w->stack[--w->depth];
        PyObject *op = (PyObject *)(item & ~(uintptr_t)1);
        if (item & 1) {
            if (add(&w->left, op) < 0) {
                return -1;
            }
            continue;
        }
        uint32_t *at = tree_of(w, op);
        if (at == NULL && tree < FIRST_TREE) {
            continue;
        }
        if (at == NULL) {
            return -1;
        }
        uint32_t was = *at;
        if (was == tree || (was != NO_TREE && tree >= FIRST_TREE)) {
            if (was != tree && was >= FIRST_TREE) {
                if (grow((void **)&w->edges, &w->edges_room, w->edge_count, sizeof *w->edges) < 0) {
                    return -1;
                }
                w->edges[w->edge_count++] = (edge){tree - FIRST_TREE, was - FIRST_TREE};
            }
            continue;
        }
        *at = tree;
        if ((is_marked(op) && push(w, item | 1) < 0) || reach_from(w, op) < 0) {
            return -1;
        }
    }
    return 0;
}

static int
is_file(PyObject *op)
{
    return PyObject_TypeCheck(op, file_type);
}

/* Put the files, and what they reach, into `left`: 0, or -1 with no memory for all of them. */
static int
walk_files(walk *w, const list *files)
{
    for (int again = 0; again < 2; again++) {
        for (size_t i = 0; i < files->count; i++) {
            if (push(w, (uintptr_t)files->items[i]) < 0) {
                return -1;
            }
        }
        /* An object that holds the file which holds it goes first, as the one that writes. What is
         * walked first ends last, so a second walk starts at these. */
        size_t others = 0;
        for (size_t i = 0; i < w->left.count; i++) {
            if (!is_file(w->left.items[i])) {
                others++;
                if (push(w, (uintptr_t)w->left.items[i]) < 0) {
                    return -1;
                }
            }
        }
        if (again && others == 0) {
            w->depth = 0;
            return 0;
        }
        w->left.count = 0;
        if (visit(w, again ? FILES_AGAIN : FILES) < 0) {
            return -1;
        }
    }
    return 0;
}

/* Walk from one root as a tree of its own, unless `all` that are to be finalized are found. */
static int
walk_from(walk *w, PyObject *root, size_t all)
{
    if (w->left.count == all) {
        return 0;
    }
    size_t before = w->left.count, edges = w->edge_count;
    if (grow((void **)&w->starts, &w->trees_room, w->trees, sizeof *w->starts) < 0
        || reach(root, w) < 0 || visit(w, FIRST_TREE + (uint32_t)w->trees) < 0) {
        return -1;
    }
    w->starts[w->trees] = (uint32_t)before;
    /* A tree that found nothing and reached no other gives its number to the next. */
    if (w->left.count > before || w->edge_count > edges) {
        w->trees++;
    }
    return 0;
}

static int
walk_values(walk *w, PyObject *names, size_t all)
{
    Py_ssize_t at = 0;
    PyObject *value;
    while (names != NULL && PyDict_Next(names, &at, NULL, &value)) {
        if (walk_from(w, value, all) < 0) {
            return -1;
        }
    }
    return 0;
}

/* Put what the walk found after the files into `ordered`, the trees by the edges between them. An
 * edge leads from a later tree to an earlier one, so one pass from the last edge back settles them
 * all. */
static int
arrange(walk *w, list *ordered)
{
    size_t trees = w->trees;
    uint32_t *after = take((trees * 3 + 1) * sizeof *after); /* each tree's turn */
    if (after == NULL) {
        return -1;
    }
    uint32_t *next = after + trees, *first = next + trees; /* the trees of each turn */
    for (size_t t = 0; t < trees; t++) {
        size_t end = t + 1 < trees ? w->starts[t + 1] : w->left.count;
        if (w->starts[t] < end) { /* one that found nothing only passes on what reached it */
            after[t] = (uint32_t)t;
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
    ordered->count = 0;
    for (size_t turn = 0; turn < trees; turn++) {
        for (uint32_t t = first[turn]; t != 0; t = next[t - 1]) {
            size_t end = t < trees ? w->starts[t] : w->left.count;
            for (size_t i = end; i-- > w->starts[t - 1];) {
                ordered->items[ordered->count++] = w->left.items[i];
            }
        }
    }
    give(after);
    return 0;
}

/* Put the objects to finalize in order: `others`, then `files`, then `w->left` from its end. What
 * there is no memory to place stays in the lists as it was. */
static void
order(walk *w, list *others, list *files, const list *modules, PyObject *names)
{
    if (walk_files(w, files) < 0) {
        w->depth = 0;
    }
    unmark(&w->left);
    leave_marked(files);
    leave_marked(others);
    size_t placed = w->left.count, all = placed + others->count;
    if (others->count < 2) { /* one alone needs no order */
        return;
    }
    int walked = walk_values(w, names, all);
    for (size_t i = 0; i < modules->count && walked == 0; i++) {
        walked = walk_values(w, PyModule_GetDict(modules->items[i]), all);
    }
    for (size_t i = others->count; i-- > 0 && walked == 0;) {
        walked = walk_from(w, others->items[i], all);
    }
    if (walked == 0) {
        (void)arrange(w, others);
    }
    w->left.count = placed;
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

/* Find and mark what the call made that has a finalizer and was not finalized yet, the newest
 * first: 0, or -1 with no memory to hold it all. */
static int
find(list *files, list *others, list *modules)
{
    struct _gc_runtime_state *gc = &_PyInterpreterState_GET()->gc;
    streams kept = {.count = 0};
    static const char *const standard[] = {"__stdin__", "__stdout__", "__stderr__"};
    for (int i = 0; i < 3; i++) {
        keep_stream(PySys_GetObject(standard[i]), &kept);
    }
    for (int rest = 0; rest < (others != NULL ? 2 : 1); rest++) { /* the files first */
        for (int g = 0; g < NUM_GENERATIONS; g++) {
            PyGC_Head *head = &gc->generations[g].head;
            for (PyGC_Head *at = _PyGCHead_PREV(head); at != head; at = _PyGCHead_PREV(at)) {
                PyObject *op = _Py_FROM_GC(at);
                if (rest && PyModule_Check(op)) {
                    (void)add(modules, op);
                }
                if (to_finalize(op, &kept) && is_file(op) != rest
                    && add_marked(rest ? others : files, op) < 0) {
                    return -1;
                }
            }
        }
    }
    return 0;
}

/* Finalize what the call made once, or its files alone: whether there was anything. `*cut` says
 * that there was no memory to hold it all. The files then wait until the rest is done. */
static int
finalize_once(PyObject *names, int files_alone, int *cut)
{
    list files = {0}, others = {0}, modules = {0};
    walk w = {0};
    spent = 0;
    *cut = find(&files, files_alone ? NULL : &others, &modules) < 0;
    if (*cut && others.count > 0) {
        unmark(&files);
        files.count = 0;
    }
    else {
        order(&w, &others, &files, &modules, names);
    }
    unmark(&others);
    unmark(&files);
    give(modules.items);
    give(w.keys);
    give(w.stack);
    give(w.starts);
    give(w.edges);
    for (size_t i = 0; i < w.left.count / 2; i++) { /* from here on, outer before inner */
        PyObject *op = w.left.items[i];
        w.left.items[i] = w.left.items[w.left.count - 1 - i];
        w.left.items[w.left.count - 1 - i] = op;
    }
    list *const turns[] = {&others, &files, &w.left};
    size_t count = 0;
    for (int turn = 0; turn < 3; turn++) {
        count += turns[turn]->count;
        for (size_t i = 0; i < turns[turn]->count; i++) {
            Py_INCREF(turns[turn]->items[i]);
        }
    }
    for (int turn = 0; turn < 3; turn++) {
        for (size_t i = 0; i < turns[turn]->count; i++) {
            PyObject_CallFinalizer(turns[turn]->items[i]);
            Py_DECREF(turns[turn]->items[i]);
        }
        give(turns[turn]->items);
    }
    return count > 0;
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
    /* A finalizer can make more objects that have one, so it looks again, a few times at most, and
     * more often where a full heap has it take them in parts. */
    int cut = 0, more = 1;
    for (int rounds = 10, parts = 100; more && rounds > 0;) {
        more = finalize_once(names, parts == 0, &cut);
        if (cut && parts > 0) {
            parts--;
        }
        else {
            rounds--;
        }
    }
    Py_RETURN_NONE;
}
