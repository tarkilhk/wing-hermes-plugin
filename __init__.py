"""Wing Companion plugin: A2UI interactive UI, email draft tools, session index, and quota history."""

from functools import partial


def register(ctx):
    from .drafts import CREATE_SCHEMA, READ_SCHEMA, create_draft, read_draft
    from .interactive_answers import (
        SCHEMA,
        SKILL,
        WHEN,
        present,
        presentation_guidance,
        turn_guidance,
    )
    from .quota_history import ensure_poller_started, record_from_cache
    from .wing_sessions import record_session_delete, record_session_open

    ctx.register_system_prompt_section(
        "wing.interactive-answers",
        presentation_guidance,
        position="after_memory",
        max_chars=1800,
    )
    if hasattr(ctx, "register_hook"):
        ctx.register_hook("pre_llm_call", partial(turn_guidance, ctx=ctx))
        ctx.register_hook("post_llm_call", record_from_cache)
        ctx.register_hook("on_session_end", record_from_cache)
        ctx.register_hook("on_session_open", record_session_open)
        ctx.register_hook("on_session_delete", record_session_delete)
    ensure_poller_started()
    ctx.register_skill(
        "interactive-answer",
        SKILL,
        description=WHEN,
        frontmatter={"metadata": {"hermes": {"requires_tools": [SCHEMA["name"]]}}},
    )
    for schema, handler in (
        (CREATE_SCHEMA, partial(create_draft, post_card=ctx.post_card)),
        (READ_SCHEMA, read_draft),
        (SCHEMA, partial(present, ctx=ctx)),
    ):
        ctx.register_tool(
            name=schema["name"],
            toolset="wing_a2ui" if schema is SCHEMA else "wing_email",
            schema=schema,
            handler=handler,
            description=schema["description"],
            emoji="☑️" if schema is SCHEMA else "✉️",
        )
