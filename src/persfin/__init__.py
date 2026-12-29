"""persfin package."""

from importlib.metadata import version

__version__ = version("persfin")


def run_server() -> None:
    """Run the server."""
    from persfin.main import main

    main()
