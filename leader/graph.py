"""
Leader LangGraph graph.

Pipeline:
  decompose_query → spawn_sub_agents → wait_for_results → synthesize
"""

import os
from langgraph.graph import StateGraph, END
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
import psycopg

from leader.nodes import (
    LeaderState,
    decompose_query_node,
    spawn_sub_agents_node,
    wait_for_results_node,
    synthesize_node,
)


async def build_graph():
    """Build and compile the leader graph with Postgres checkpointer."""

    conn = await psycopg.AsyncConnection.connect(os.environ["DB_URL"], autocommit=True)
    checkpointer = AsyncPostgresSaver(conn)
    await checkpointer.setup()

    graph = StateGraph(LeaderState)

    graph.add_node("decompose_query",  decompose_query_node)
    graph.add_node("spawn_sub_agents", spawn_sub_agents_node)
    graph.add_node("wait_for_results", wait_for_results_node)
    graph.add_node("synthesize",       synthesize_node)

    graph.set_entry_point("decompose_query")
    graph.add_edge("decompose_query",  "spawn_sub_agents")
    graph.add_edge("spawn_sub_agents", "wait_for_results")
    graph.add_edge("wait_for_results", "synthesize")
    graph.add_edge("synthesize",       END)

    return graph.compile(checkpointer=checkpointer)
