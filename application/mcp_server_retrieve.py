import logging
import sys
import os

_script_dir = os.path.dirname(os.path.abspath(__file__))
if _script_dir not in sys.path:
    sys.path.insert(0, _script_dir)

import mcp_retrieve

from mcp.server.mcpserver import MCPServer

logging.basicConfig(
    level=logging.INFO,
    format="%(filename)s:%(lineno)d | %(message)s",
    handlers=[logging.StreamHandler(sys.stderr)],
)
logger = logging.getLogger("retrieve-server")

try:
    mcp = MCPServer(
        name="mcp-retrieve",
        instructions=(
            "You are a helpful assistant. "
            "You retrieve documents in RAG from a Managed Knowledge Base. "
            "Results are scoped to the current user's uploaded documents only "
            "(metadata owner filter + managed hybrid search + managed reranker)."
        ),
    )
    logger.info("MCP server initialized successfully")
except Exception as e:
    err_msg = f"Error: {str(e)}"
    logger.info(f"{err_msg}")


######################################
# RAG
######################################
@mcp.tool()
def retrieve(keyword: str) -> str:
    """
    Query the keyword using RAG based on the Managed Knowledge Base.
    Only returns documents owned by the current user (metadata owner filter).
    Uses managed hybrid search and the service-managed reranker.
    keyword: the keyword to query
    return: the result of query
    """
    logger.info(f"search --> keyword: {keyword}")

    return mcp_retrieve.retrieve(keyword)


if __name__ == "__main__":
    mcp.run(transport="stdio")
