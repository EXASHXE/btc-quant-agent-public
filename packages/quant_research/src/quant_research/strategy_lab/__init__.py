"""Offline strategy algorithms and static S9 research catalog."""

from quant_core import __version__ as core_version
from quant_core.strategy_contracts import canonical_sha256

from .. import __version__

# The legacy spec fields require SHA-256-shaped identities.
PACKAGE_DEPENDENCIES = {
    "quant-core": canonical_sha256(["quant-core", core_version]),
    "quant-research": canonical_sha256(["quant-research", __version__]),
}
