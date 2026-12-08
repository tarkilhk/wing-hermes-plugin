"""Wing email draft tools and dashboard voice transport."""

from functools import partial


def register(ctx):
    from .drafts import CREATE_SCHEMA, READ_SCHEMA, create_draft, read_draft
    from .interactive_answers import SCHEMA, SKILL, WHEN, present, presentation_guidance

    ctx.register_system_prompt_section(
        "wing.interactive-answers", presentation_guidance, position="after_memory", max_chars=650
    )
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
            toolset="wing_answers" if schema is SCHEMA else "wing_email",
            schema=schema,
            handler=handler,
            description=schema["description"],
            emoji="☑️" if schema is SCHEMA else "✉️",
        )
