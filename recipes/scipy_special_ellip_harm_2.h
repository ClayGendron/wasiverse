/* For scipy.special's ellip_harm_2, through recipes/scipy_file_includes.txt (
 * Revised at build): its Cython `cdef public` wrap_PyUFunc_getfperr is defined by five other
 * modules too (each one line, PyUFunc_getfperr()); renamed here, scipy.special._ufuncs keeps it. */
#define wrap_PyUFunc_getfperr wrap_PyUFunc_getfperr_ellip_harm_2
