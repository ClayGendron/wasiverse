/* For scipy.special's _special_ufuncs, through recipes/scipy_file_includes.txt. It makes xsf's
 * functions inline, as recipes/scipy_special_xsf.h does for every module that includes xsf. It also
 * renames, for this module alone, what xsf defines in headers outside XSF_HOST_DEVICE: the
 * namespaces xsf::numpy (its ufunc, gufunc and set_error_check_fpe) and xsf::numbers (i_v),
 * wrap_PyUFunc_getfperr, and xsf::struve_h and struve_l (xsf/struve.h). scipy.special._ufuncs keeps
 * the names, and each copy is the same code. */
#include "scipy_special_xsf.h"
#define numpy numpy_special_ufuncs
#define numbers numbers_special_ufuncs
#define wrap_PyUFunc_getfperr wrap_PyUFunc_getfperr_special_ufuncs
#define struve_h struve_h_special_ufuncs
#define struve_l struve_l_special_ufuncs
