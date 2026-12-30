from typing import Any, Literal, Optional

from app.ai.gemini_client import embed_text


async def generate_embedding(
    text: str,
    task_type: str = "RETRIEVAL_DOCUMENT",
    *,
    client: Optional[Any] = None,
    redis: Optional[Any] = None,
    priority: Literal["search", "background"] = "search",
) -> list[float]:
    """
    Generate an L2-normalized text embedding via `gemini_client.embed_text`.

    `task_type` is RETRIEVAL_DOCUMENT for indexed jobs and RETRIEVAL_QUERY
    for search queries.
    """
    return await embed_text(
        text,
        task_type=task_type,
        client=client,
        redis=redis,
        priority=priority,
    )
