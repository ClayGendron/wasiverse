/* For scipy.optimize.cython_optimize._zeros only, through recipes/scipy_file_includes.txt. It and
 * scipy.optimize._zeros share the init name PyInit__zeros, and only one module may keep that name
 * in one static link. scripts/gen_inittab.py's RENAMED table names the same rename. */
#define PyInit__zeros PyInit_scipy_optimize_cython_optimize__zeros
