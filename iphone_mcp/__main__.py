"""Allow running the MCP server via `python3 -m iphone_mcp`."""

from .server import run_stdio_server


def main() -> None:
    run_stdio_server()


if __name__ == "__main__":
    main()
