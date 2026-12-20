/* For sklearn.cluster._hdbscan._tree only, through recipes/sklearn_file_includes.txt. It and
 * sklearn.tree._tree share the init name PyInit__tree, and only one module may keep that name in
 * one static link. scripts/gen_inittab.py's RENAMED table names the same rename. */
#define PyInit__tree PyInit_sklearn_cluster__hdbscan__tree
