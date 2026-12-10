#!/usr/bin/env python3
"""
Ghostfolio MCP Server

Provides a Model Context Protocol (MCP) server exposing tools that interact with the Ghostfolio API.
"""

import logging
import os
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version

from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp import settings
from fastmcp.server.middleware.rate_limiting import SlidingWindowRateLimitingMiddleware
from fastmcp.server.transforms.search import BM25SearchTransform
from fastmcp.server.transforms.search import RegexSearchTransform
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from ghostfolio_mcp.auth import build_auth_provider
from ghostfolio_mcp.ghostfolio_client import get_ghostfolio_config_from_env
from ghostfolio_mcp.ghostfolio_client import get_transport_config_from_env
from ghostfolio_mcp.sentry_init import init_sentry
from ghostfolio_mcp.tools import register_tools
from ghostfolio_mcp.utils import HEALTH_PATH
from ghostfolio_mcp.utils import HTTP_TRANSPORTS
from ghostfolio_mcp.utils import TRANSPORT_ALIASES
from ghostfolio_mcp.utils import VALID_TRANSPORTS

# Load environment variables
load_dotenv()

# Configure FastMCP defaults
settings.show_server_banner = False
settings.check_for_updates = "off"

# Configure logging. An unknown or lowercase LOG_LEVEL must not take the server
# down, so resolve it leniently and fall back to INFO.
_requested_log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
_resolved_log_level = logging.getLevelNamesMapping().get(_requested_log_level)
logging.basicConfig(
    level=_resolved_log_level if _resolved_log_level is not None else logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Initialize optional Sentry monitoring. This runs after logging is configured
# so that its "enabled" message is not dropped.
init_sentry()

if _resolved_log_level is None:
    logger.warning(
        "Unknown LOG_LEVEL %r - falling back to INFO. Valid values: %s",
        _requested_log_level,
        ", ".join(logging.getLevelNamesMapping()),
    )

# Get package version
try:
    __version__ = version("ghostfolio-mcp")
except PackageNotFoundError:
    __version__ = "0.0.1"

try:
    GHOSTFOLIO_CONFIG = get_ghostfolio_config_from_env()
    TRANSPORT_CONFIG = get_transport_config_from_env()
except Exception as e:
    logger.error(f"Invalid configuration: {e}")
    raise

auth_provider = build_auth_provider(TRANSPORT_CONFIG)

# The instructions deliberately name no tool that READ_ONLY_MODE or
# GHOSTFOLIO_DISABLED_TAGS can withhold, and promise no write. The client
# already sends the model the tools it can call; a second, static list here
# contradicts that one whenever tools are hidden, and a model trusts a list of
# capabilities over a caveat in front of it.
_READ_ONLY_NOTICE = (
    "## This server is running in READ-ONLY mode\n"
    "It cannot change anything in Ghostfolio, whatever the user confirms: no "
    "write tool is registered. Changes must be made by an operator outside "
    "this server.\n\n"
)

_INSTRUCTIONS = (
    "This MCP server exposes tools for a Ghostfolio instance, for personal finance "
    "and portfolio tracking.\n\n"
    "Its tools cover accounts and their balance history (the series that drives an "
    "account's cash figure elsewhere), activities and transactions (e.g. BUY, SELL, "
    "DIVIDEND, INTEREST, FEE, LIABILITY), the user's watchlist, portfolio analytics "
    "(details, allocations, holdings, performance charts and benchmark comparisons), "
    "market data and symbols across data sources (YAHOO, COINGECKO, MANUAL) with "
    "historical prices, asset profiles, historical exchange rates for multi-currency "
    "portfolio reporting, full portfolio exports and structured dividend "
    "transactions for import. The server configuration decides which of them you "
    "can call: your tool list is the authority, not this description.\n\n"
    "Guidelines:\n"
    "- Tools that look data up for a single day (exchange rates, historical prices, "
    "benchmark comparison start dates) take dates as 'YYYY-MM-DD'."
)

_WRITE_GUIDANCE = (
    "\n\nChanging data:\n"
    "- When adding/updating data, ensure ISO-8601 formatting is used for dates "
    "(e.g., 'YYYY-MM-DDTHH:MM:SS.sssZ' or 'YYYY-MM-DD').\n"
    "- Profile metadata updates and custom price entries are only supported for the "
    "'MANUAL' data source.\n"
    "- Entries written to an account's balance history directly change the cash "
    "figure shown for that account elsewhere."
)


def _build_instructions() -> str:
    """Assemble the server instructions for the configuration actually in force."""
    if GHOSTFOLIO_CONFIG.read_only_mode:
        return _READ_ONLY_NOTICE + _INSTRUCTIONS
    return _INSTRUCTIONS + _WRITE_GUIDANCE


# Initialize FastMCP server
mcp = FastMCP(
    name="Ghostfolio MCP Server",
    version=__version__,
    instructions=_build_instructions(),
    auth=auth_provider,
)

# Register all tools
register_tools(mcp, GHOSTFOLIO_CONFIG)


@mcp.custom_route(HEALTH_PATH, methods=["GET"], include_in_schema=False)
async def health(_request: Request) -> PlainTextResponse:
    """Liveness probe for the HTTP transports.

    Answering proves the server handles requests, which a TCP connect does not:
    the kernel completes the handshake even while the event loop is stuck. It
    deliberately does not call Ghostfolio, so an outage there does not get a
    healthy MCP server restarted. FastMCP serves custom routes outside the
    bearer-token and OIDC auth, so the container healthcheck needs no
    credentials.
    """
    return PlainTextResponse("ok")


def configure_component_visibility() -> None:
    """Apply server-level visibility transforms for read-only and disabled tags."""

    if GHOSTFOLIO_CONFIG.read_only_mode:
        logger.info("Read-only mode is enabled - restricting to read-only components")
        mcp.enable(tags={"read-only"}, only=True)

    if GHOSTFOLIO_CONFIG.disabled_tags:
        logger.info(
            "Disabled tags configured: %s - disabling matching components",
            GHOSTFOLIO_CONFIG.disabled_tags,
        )
        mcp.disable(tags=GHOSTFOLIO_CONFIG.disabled_tags)


def configure_tool_search() -> None:
    """Apply the optional FastMCP tool-search transform."""

    if not GHOSTFOLIO_CONFIG.tool_search_enabled:
        return

    strategy = GHOSTFOLIO_CONFIG.tool_search_strategy
    max_results = GHOSTFOLIO_CONFIG.tool_search_max_results

    if strategy == "regex":
        mcp.add_transform(RegexSearchTransform(max_results=max_results))
    else:
        mcp.add_transform(BM25SearchTransform(max_results=max_results))

    logger.info(
        "Tool search is enabled - strategy=%s, max_results=%s",
        strategy,
        max_results,
    )


configure_component_visibility()
configure_tool_search()

# Optional rate limiting
if GHOSTFOLIO_CONFIG.rate_limit_enabled:
    logger.info("Rate limiting is enabled - applying middleware")
    mcp.add_middleware(
        SlidingWindowRateLimitingMiddleware(
            max_requests=GHOSTFOLIO_CONFIG.rate_limit_max_requests,
            window_minutes=GHOSTFOLIO_CONFIG.rate_limit_window_minutes,
        )
    )


def main():
    # A typo must not fall back to stdio: the HTTP port would never open while
    # the container healthcheck, which skips non-HTTP transports, kept reporting
    # healthy. Checked here rather than at import, because `fastmcp run` imports
    # this module but picks the transport itself.
    if TRANSPORT_CONFIG.transport_type not in VALID_TRANSPORTS:
        logger.error(
            "Unknown MCP_TRANSPORT %r. Valid values: %s",
            TRANSPORT_CONFIG.transport_type,
            ", ".join([*sorted(VALID_TRANSPORTS), *TRANSPORT_ALIASES]),
        )
        raise SystemExit(1)

    # Basic validation
    if not all([GHOSTFOLIO_CONFIG.ghostfolio_url, GHOSTFOLIO_CONFIG.token]):
        logger.error(
            "Missing required Ghostfolio configuration (GHOSTFOLIO_URL or GHOSTFOLIO_TOKEN). Check your .env file."
        )
        raise SystemExit(1)

    if (
        TRANSPORT_CONFIG.transport_type in HTTP_TRANSPORTS
        and not TRANSPORT_CONFIG.http_bearer_token
        and not TRANSPORT_CONFIG.oidc_enabled
    ):
        logger.warning(
            "WARNING: MCP_HTTP_BEARER_TOKEN is not set. The MCP server will run WITHOUT authentication. "
            "Ensure the server is not exposed to untrusted networks (e.g. bind to 127.0.0.1 instead of 0.0.0.0)."
        )

    logger.info(
        f"Starting Ghostfolio MCP Server at {GHOSTFOLIO_CONFIG.ghostfolio_url} ..."
    )

    # Choose transport based on configuration
    if TRANSPORT_CONFIG.transport_type == "sse":
        logger.info(
            f"Using HTTP SSE transport on {TRANSPORT_CONFIG.http_host}:{TRANSPORT_CONFIG.http_port}"
        )
        if TRANSPORT_CONFIG.oidc_enabled:
            logger.info("OIDC authentication enabled for SSE transport")
        elif TRANSPORT_CONFIG.http_bearer_token:
            logger.info("Bearer token authentication enabled for SSE transport")

        # Run with HTTP SSE transport
        mcp.run(
            transport="sse",
            host=TRANSPORT_CONFIG.http_host,
            port=TRANSPORT_CONFIG.http_port,
        )
    elif TRANSPORT_CONFIG.transport_type == "http":
        logger.info(
            f"Using HTTP Streamable transport on {TRANSPORT_CONFIG.http_host}:{TRANSPORT_CONFIG.http_port}"
        )
        if TRANSPORT_CONFIG.oidc_enabled:
            logger.info("OIDC authentication enabled for Streamable transport")
        elif TRANSPORT_CONFIG.http_bearer_token:
            logger.info("Bearer token authentication enabled for Streamable transport")

        # Run with HTTP Streamable transport
        mcp.run(
            transport="http",
            host=TRANSPORT_CONFIG.http_host,
            port=TRANSPORT_CONFIG.http_port,
        )
    else:
        # STDIO transport
        logger.info("Using STDIO transport")
        mcp.run()


if __name__ == "__main__":
    main()
