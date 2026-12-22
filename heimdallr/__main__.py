import argparse


def main() -> None:
    parser = argparse.ArgumentParser(prog="heimdallr")
    parser.add_argument(
        "command",
        nargs="?",
        default="gui",
        choices=["gui", "mcp", "daemon"],
        help="gui: window (default); mcp: MCP server on stdio; daemon: SSH session holder",
    )
    command = parser.parse_args().command
    # Imported late: the MCP server must not need GTK, nor the GUI the MCP SDK.
    if command == "gui":
        from .gui import run
    elif command == "mcp":
        from .mcp_server import run
    else:
        from .daemon import run
    run()


if __name__ == "__main__":
    main()
