"""
Sub-agent LangGraph graph.

Pipeline:
  web_search → llm_reasoning → summarize → write_result
  any node can route to handle_failure on exception
"""

from langgraph.graph import StateGraph, END
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
import psycopg
import os

from sub_agent.nodes import (
    SubAgentState,
    web_search_node,
    llm_reasoning_node,
    summarize_node,
    write_result_node,
    handle_failure_node,
    route_after_node,
)


async def build_graph():
    """Build and compile the sub-agent graph with Postgres checkpointer."""

    conn = await psycopg.AsyncConnection.connect(os.environ["DB_URL"], autocommit=True)
    checkpointer = AsyncPostgresSaver(conn)
    await checkpointer.setup()

    graph = StateGraph(SubAgentState)

    # nodes
    graph.add_node("web_search",      web_search_node)
    graph.add_node("llm_reasoning",   llm_reasoning_node)
    graph.add_node("summarize",       summarize_node)
    graph.add_node("write_result",    write_result_node)
    graph.add_node("handle_failure",  handle_failure_node)

    # entry
    graph.set_entry_point("web_search")

    # conditional routing after each node —
    # route to handle_failure if failure_reason is set,
    # otherwise proceed to next step
    graph.add_conditional_edges("web_search",    route_after_node)
    graph.add_conditional_edges("llm_reasoning", route_after_node)
    graph.add_conditional_edges("summarize",     route_after_node)

    # terminal nodes
    graph.add_edge("write_result",   END)
    graph.add_edge("handle_failure", END)

    return graph.compile(checkpointer=checkpointer)
