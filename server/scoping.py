def scoped_thread_id(user_id: str, thread_id: str) -> str:
    """The ONLY place that builds the checkpoint key. The client only ever knows thread_id."""
    return f"{user_id}:{thread_id}"
