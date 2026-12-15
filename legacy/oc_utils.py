"""Keep standalone legacy scripts on the shared OpenShift CLI implementation."""

import importlib.util
import sys
from pathlib import Path

# Legacy helpers such as keycloak.py remain in tests/ during the migration.
sys.path.append(str(Path(__file__).resolve().parents[1] / "tests"))

_spec = importlib.util.spec_from_file_location(
    "_legacy_shared_oc_utils", Path(__file__).resolve().parents[1] / "tests" / "oc_utils.py"
)
_shared = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_shared)
add_kubeconfig_arg = _shared.add_kubeconfig_arg
apply_kubeconfig_from_args = _shared.apply_kubeconfig_from_args
configure_kubeconfig = _shared.configure_kubeconfig
oc_cmd = _shared.oc_cmd
