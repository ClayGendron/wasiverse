/* For scipy.special's cython_special, through recipes/scipy_file_includes.txt. Its Cython
 * `cdef public` wrap_PyUFunc_getfperr is defined by five other modules too, each as the one line
 * PyUFunc_getfperr(). This module's copy is renamed here, and scipy.special._ufuncs keeps the
 * name. */
#define wrap_PyUFunc_getfperr wrap_PyUFunc_getfperr_cython_special
