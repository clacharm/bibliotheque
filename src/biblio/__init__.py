"""bibliotheque: a personal e-book library."""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

try:
    __version__ = _pkg_version("bibliotheque")
except PackageNotFoundError:  # run from a checkout without `uv sync`
    __version__ = "0.0.0"
