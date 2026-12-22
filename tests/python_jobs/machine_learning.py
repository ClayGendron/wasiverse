"""Golden job: scikit-learn fits one model of each compiled family on the datasets it
ships. Usage: machine_learning.py <data dir> <out dir> (both unused). Runs natively (the oracle)
and in the guest; its output must be byte-identical in both.

The datasets load from the zip through importlib.resources, unchanged. Values print with 9
significant digits for direct results and 6 for iterative ones, whose solvers get tolerances far
tighter than the digits printed; every input is fixed or seeded.
"""

from importlib.metadata import version

import numpy as np
from sklearn import datasets
from sklearn.cluster import KMeans
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score
from sklearn.model_selection import cross_val_score, train_test_split
from sklearn.neighbors import KNeighborsClassifier
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.svm import SVC
from sklearn.tree import DecisionTreeClassifier

D = ".9g"  # direct results
IT = ".6g"  # iterative results


def f(x, k=D):
    return format(float(x) + 0.0, k)


def fs(xs, k=D):
    return "[" + ", ".join(f(x, k) for x in np.ravel(xs)) + "]"


names = ["scikit-learn", "scipy", "numpy", "pandas", "joblib", "threadpoolctl", "narwhals"]
print("versions", " ".join(f"{n}={version(n)}" for n in names))

iris = datasets.load_iris()
digits = datasets.load_digits()
cancer = datasets.load_breast_cancer()
wine = datasets.load_wine(as_frame=True)
X_tr, X_te, y_tr, y_te = train_test_split(
    iris.data, iris.target, test_size=0.3, random_state=0, stratify=iris.target
)

tree = DecisionTreeClassifier(random_state=0).fit(X_tr, y_tr)
print(
    "tree nodes",
    tree.tree_.node_count,
    "depth",
    tree.get_depth(),
    "importances",
    fs(tree.feature_importances_),
)
print("tree accuracy", f(accuracy_score(y_te, tree.predict(X_te))))
logreg = make_pipeline(StandardScaler(), LogisticRegression(tol=1e-12, max_iter=10_000))
logreg.fit(X_tr, y_tr)
print("logreg accuracy", f(logreg.score(X_te, y_te)), "coef", fs(logreg[-1].coef_, IT))
km = KMeans(n_clusters=3, n_init=10, random_state=0).fit(iris.data)
print("kmeans inertia", f(km.inertia_, IT), "sizes", sorted(np.bincount(km.labels_).tolist()))

Xc_tr, Xc_te, yc_tr, yc_te = train_test_split(
    cancer.data, cancer.target, random_state=0, stratify=cancer.target
)
svc = make_pipeline(StandardScaler(), SVC(random_state=0)).fit(Xc_tr, yc_tr)
print("svc accuracy", f(svc.score(Xc_te, yc_te)), "support vectors", svc[-1].n_support_.tolist())
knn = KNeighborsClassifier(n_neighbors=3, algorithm="kd_tree")
print("knn digits cv", fs(cross_val_score(knn, digits.data, digits.target, cv=5)))

hgb = HistGradientBoostingClassifier(max_iter=30, random_state=0)
Xw, yw = wine.data, wine.target
Xw_tr, Xw_te, yw_tr, yw_te = train_test_split(Xw, yw, random_state=0, stratify=yw)
hgb.fit(Xw_tr, yw_tr)
print("hist gradient boosting accuracy", f(hgb.score(Xw_te, yw_te)))
