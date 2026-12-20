/* For sklearn.manifold._utils only, through recipes/sklearn_file_includes.txt. It and
 * sklearn.tree._utils share the init name PyInit__utils, and only one module may keep that name in
 * one static link. scripts/gen_inittab.py's RENAMED table names the same rename. */
#define PyInit__utils PyInit_sklearn_manifold__utils
