from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("indexwatch")
except PackageNotFoundError:  # run from a checkout that was never installed
    __version__ = "unknown"
