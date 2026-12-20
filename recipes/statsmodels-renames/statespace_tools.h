/* For statsmodels.tsa.statespace._tools only, through recipes/statsmodels_file_includes.txt. It and
 * scipy.sparse.csgraph._tools share the init name PyInit__tools, and only one module may keep that
 * name in one static link. scripts/gen_inittab.py's RENAMED table names the same rename. */
#define PyInit__tools PyInit_statsmodels_tsa_statespace__tools
