"""Run the scrapper MCP server on stdio: ``python -m src.mcp_server``."""

from src.config import configure_logging, settings
from src.mcp_server.server import build_server


def main() -> None:
    configure_logging(settings.log_level)
    build_server().run(transport="stdio")


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    main()
