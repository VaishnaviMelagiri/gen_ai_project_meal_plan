import os
import sys

# Make the generate_meal Lambda modules importable from tests.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO_ROOT, "backend", "lambdas", "generate_meal"))
