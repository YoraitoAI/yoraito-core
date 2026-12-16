"""A small tool-calling agent loop.

The reusable half of a chat product: build the messages, let the model choose a tool, run it, feed
the result back, stop on an answer or a limit. It knows nothing about a chat store, attachments, an
organisation or a UI.

It is deliberately explicit:

- every step emits an event, so a UI or a log can show what happened;
- side-effect tools are refused unless the caller allows them;
- a skill can be selected first, and its method is added to the system message;
- the loop stops on a final answer, a step limit, a spend limit or an error.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .llm import ChatMessage, ChatResult, Usage
from .skills import SkillIndex, SkillManifest
from .tools import ToolRegistry

AGENT_RULES = """\
Rules:
- Every number you report must come from a tool result. Do not calculate or estimate figures yourself.
- Say where a number came from: the tool, the period or as-of date, and any id it returned.
- If a tool returns nothing or an error, say so. Do not fill gaps with assumptions.
- Tools that change data are refused unless the user has allowed them. Describe the change first.
- Never ask for or repeat passwords, API keys or tokens."""


@dataclass
class AgentEvent:
    kind: str
    data: dict = field(default_factory=dict)


@dataclass
class AgentResult:
    messages: list[ChatMessage]
    events: list[AgentEvent]
    stopped: str
    usage: Usage
    answer: str = ""
    skill: str | None = None


class Agent:
    def __init__(self, chat: Callable[..., ChatResult], tools: ToolRegistry | None = None,
                 skills: SkillIndex | None = None, system: str = "", max_steps: int = 8,
                 max_cost_usd: float | None = None, on_event: Callable[[AgentEvent], None] | None = None,
                 allow_side_effects: bool = False, max_tool_output: int = 4000) -> None:
        self.chat = chat
        self.tools = tools
        self.skills = skills
        self.system = system
        self.max_steps = max(1, int(max_steps))
        self.max_cost_usd = max_cost_usd
        self.on_event = on_event
        self.allow_side_effects = allow_side_effects
        self.max_tool_output = max_tool_output

    def _emit(self, events: list[AgentEvent], kind: str, **data: Any) -> None:
        event = AgentEvent(kind, data)
        events.append(event)
        if self.on_event:
            with contextlib.suppress(Exception):  # an event observer that fails must not stop the run
                self.on_event(event)

    def run(self, request: str, context: Mapping[str, Any] | None = None,
            skill_id: str | None = None) -> AgentResult:
        if not isinstance(request, str) or not request.strip():
            raise ValueError("request is empty")

        events: list[AgentEvent] = []
        usage = Usage()
        skill: SkillManifest | None = None

        if skill_id and self.skills:
            skill = self.skills.by_id.get(skill_id)
        elif self.skills:
            decision = self.skills.select(request, context or {})
            skill = decision.skill
            if skill:
                self._emit(events, "skill", id=skill.id, score=round(decision.score, 2),
                           reasons=decision.reasons, ambiguous=decision.ambiguous)

        system_parts = [AGENT_RULES]
        if self.system.strip():
            system_parts.insert(0, self.system.strip())
        if skill:
            method = f"Use this method: {skill.name}. {skill.description}"
            if skill.outputs:
                method += " Return: " + ", ".join(skill.outputs) + "."
            system_parts.append(method)
        if context:
            system_parts.append("Context: " + json.dumps(dict(context), default=str, sort_keys=True)[:4000])

        messages: list[ChatMessage] = [
            ChatMessage(role="system", content="\n\n".join(system_parts)),
            ChatMessage(role="user", content=request),
        ]
        schema = self.tools.list("openai") if self.tools else None

        for step in range(self.max_steps):
            if self.max_cost_usd is not None and usage.cost_usd > self.max_cost_usd:
                self._emit(events, "stop", reason="budget", cost_usd=usage.cost_usd)
                return AgentResult(messages, events, "budget", usage,
                                   answer=messages[-1].content or "", skill=skill.id if skill else None)
            self._emit(events, "step", index=step)
            try:
                result = self.chat(messages, schema)
            except Exception as error:
                self._emit(events, "error", message=f"{type(error).__name__}: {error}")
                return AgentResult(messages, events, "error", usage, answer="", skill=skill.id if skill else None)

            usage = usage.add(result.usage)
            messages.append(result.message)
            self._emit(events, "model", text=result.text[:500],
                       tool_calls=[call.name for call in result.tool_calls],
                       cost_usd=result.usage.cost_usd)

            if not result.tool_calls:
                if self.max_cost_usd is not None and usage.cost_usd > self.max_cost_usd:
                    self._emit(events, "stop", reason="budget", cost_usd=usage.cost_usd)
                    return AgentResult(messages, events, "budget", usage, answer=result.text,
                                       skill=skill.id if skill else None)
                self._emit(events, "final", text=result.text[:500])
                return AgentResult(messages, events, "final", usage, answer=result.text,
                                   skill=skill.id if skill else None)

            for call in result.tool_calls:
                self._emit(events, "tool", name=call.name, id=call.id)
                if self.tools is None:
                    outcome_ok, content = False, "no tools are registered"
                else:
                    outcome = self.tools.invoke(
                        call.name, call.arguments,
                        allow_side_effects=self.allow_side_effects,
                        on_call=lambda record: self._emit(events, "audit", name=record.name,
                                                          ok=record.ok, error=record.error),
                    )
                    outcome_ok = outcome.ok
                    payload = outcome.value if outcome.ok else {"error": outcome.error}
                    content = json.dumps(payload, default=str)[: self.max_tool_output]
                messages.append(ChatMessage(role="tool", content=content,
                                            tool_call_id=call.id, name=call.name))
                self._emit(events, "observation", name=call.name, ok=outcome_ok)

        self._emit(events, "stop", reason="max_steps")
        return AgentResult(messages, events, "max_steps", usage,
                           answer=messages[-1].content or "", skill=skill.id if skill else None)
