"""Wing Companion plugin: A2UI interactive UI, email draft tools, session index, quota history, and async A2A remote agents."""

import logging
from functools import partial

log = logging.getLogger(__name__)


def register(ctx):
    from .a2a import (
        DELEGATE_SCHEMA,
        SKILL_DESCRIPTION,
        SKILL_NAME,
        SKILL_PATH,
        delegate_async,
        start_broker_if_default,
    )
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
    try:
        start_broker_if_default(ctx)
    except Exception:
        log.warning("Wing A2A host broker failed to start", exc_info=True)
    ctx.register_skill(
        "interactive-answer",
        SKILL,
        description=WHEN,
        frontmatter={"metadata": {"hermes": {"requires_tools": [SCHEMA["name"]]}}},
    )
    ctx.register_skill(
        SKILL_NAME,
        SKILL_PATH,
        description=SKILL_DESCRIPTION,
        frontmatter={"metadata": {"hermes": {"requires_tools": [DELEGATE_SCHEMA["name"]]}}},
    )
    for schema, toolset, handler, emoji in (
        (CREATE_SCHEMA, "wing_email", partial(create_draft, post_card=ctx.post_card), "✉️"),
        (READ_SCHEMA, "wing_email", read_draft, "✉️"),
        (SCHEMA, "wing_a2ui", partial(present, ctx=ctx), "☑️"),
        (DELEGATE_SCHEMA, "wing_a2a", partial(delegate_async, ctx=ctx), "🌐"),
    ):
        ctx.register_tool(
            name=schema["name"],
            toolset=toolset,
            schema=schema,
            handler=handler,
            description=schema["description"],
            emoji=emoji,
        )
