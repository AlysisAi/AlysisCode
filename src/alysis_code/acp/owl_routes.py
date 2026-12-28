"""Source-bound Owl choices. Only capabilities already known to the session are advertised."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

# Keep provider configuration and credentials out of the ACP handshake.
if TYPE_CHECKING:
    from ..ai_sources import AiSource, AiSources, Choice, SourceModel


def capabilities(model: SourceModel) -> dict[str, Any]:
    from ..ai_sources import PlanModel
    from ..model_registry import ModelMeta
    from ..token_budget import compute_input_budget

    limit = model.max_input if isinstance(model, PlanModel) else None
    budget = None
    if model.window and model.output:
        budget = compute_input_budget(
            ModelMeta(
                model.id,
                model.window,
                model.output,
                max_input_tokens=limit,
                provider_max_input_tokens=model.provider_max_input,
            )
        )
    return {
        key: value
        for key, value in {
            "contextWindow": model.window,
            "maxInput": limit,
            "effectiveInputBudget": budget,
            "maxOutput": model.output,
            "effortLevels": list(model.efforts),
            "defaultEffort": model.default_effort,
            "vision": model.reads_images if isinstance(model, PlanModel) else model.vision,
        }.items()
        if value is not None and value != [] and value != ""
    }


# Guidance for the Owl, independent of how the person described the task.
_WORKER_GUIDANCE = {
    "gpt-6-luna": "Source checks and tool-assisted research",
    "claude-haiku-5-5": "Knowledge work, extraction and short drafts",
    "gpt-6.1-terra": "Technical analysis and multi-source synthesis",
    "deepseek-v4.1-flash": "Multi-step app workflows and tool use",
    "claude-sonnet-5-5": "Independent code review and nuanced writing",
    "gpt-6.2-sol": "Hard reasoning and debugging",
    "gemini-4-neon": "Spreadsheet and document analysis",
}


def worker_card(model: SourceModel) -> dict[str, Any]:
    from ..ai_sources import PlanModel

    card = {"id": model.id, **capabilities(model)}
    if isinstance(model, PlanModel) and model.rates:
        if model.plan_id in ("plan_5", "plan_15"):
            card["tier"] = model.tier
            if guidance := _WORKER_GUIDANCE.get(model.id):
                card["useFor"] = guidance
        card["ledgerUnitsPerMillionTokens"] = {
            name: model.rates[name] for name in ("input", "output") if name in model.rates
        }
    return card


def mode_effort(value: str, model: SourceModel | None) -> str:
    """The picker and the main Owl use the same supported mode default."""
    from ..ai_sources import OWL_MODES, PlanModel

    if isinstance(model, PlanModel):
        mode = OWL_MODES.get((model.plan_id, value))
        if mode and model.id == mode.main.model and mode.effort in model.efforts:
            return mode.effort
    return ""


def option(value: str, name: str, model: SourceModel | None) -> dict[str, Any]:
    result: dict[str, Any] = {"value": value, "name": name}
    if model is not None and (metadata := capabilities(model)):
        if effort := mode_effort(value, model):
            metadata["defaultEffort"] = effort
        result["_meta"] = {"alysis": metadata}
    return result


def current(choice: Choice | None) -> SourceModel | None:
    if choice is None:
        return None
    return next((m for m in choice.source.models if m.id == choice.model), None)


def worker_models(choice: Choice | None) -> list[SourceModel]:
    """Only automatic modes can offer alternate workers from their own live plan."""
    from ..ai_sources import AUTO, MAXI, OWL_MODES, PlanModel

    selected = current(choice)
    if selected is None or choice is None:
        return []
    result = [selected]
    if (
        choice.value in (AUTO, MAXI)
        and choice.source.kind == "plan"
        and isinstance(selected, PlanModel)
        and selected.tier
    ):
        if mode := OWL_MODES.get((selected.plan_id, choice.value)):
            result.extend(
                m
                for m in mode.available(selected.plan_id, choice.source.models, for_workers=True)
                if m.id != selected.id
            )
            return result
        # Preserve the same-tier policy for older catalogs.
        peers = [
            m
            for m in choice.source.models
            if isinstance(m, PlanModel)
            and m.id != selected.id
            and m.tier == selected.tier
            and m.cost is not None
        ]
        if peers:
            result.append(max(peers, key=lambda m: m.window or 0))
            result.extend(m for m in sorted(peers, key=lambda m: m.cost or 0) if m not in result)
    return result[:4]


def offers_effort(model: SourceModel | None, effort: str, source: AiSource | None) -> bool:
    """Whether the effort can be sent. A list that wasn't read is no refusal: the effort was
    offered when it was saved, and the provider judges the request as usual."""
    if not effort or (source is not None and source.discovery_incomplete):
        return True
    return model is not None and effort in model.efforts


def resolve(
    choice: Choice | None, model: str, effort: str, sources: AiSources | None
) -> Choice | None:
    from ..ai_sources import Choice, value_of

    if choice is None or sources is None:
        if model or effort:
            raise ValueError("This worker inherits the session model and effort.")
        return None
    active = sources.get(choice.source.profile)
    if (
        active is None
        or active.kind != choice.source.kind
        or (active.kind == "plan" and active.discovery_incomplete)
        or active.account_scope != choice.source.account_scope
    ):
        raise ValueError("The chosen source is no longer available.")
    # A refreshed plan with no models grants no access. Personal keys allow custom IDs, and an
    # account whose list couldn't be read answers for the model itself.
    requires_listing = active.kind == "plan" or (
        active.kind == "account" and bool(active.models) and not active.discovery_incomplete
    )
    if requires_listing and not active.has(choice.model):
        raise ValueError("The selected model is no longer available.")
    refreshed = Choice(choice.value, active, choice.model)
    selected = next((m for m in worker_models(refreshed) if m.id == (model or choice.model)), None)
    if model and selected is None and model != choice.model:
        raise ValueError("Choose one of the listed worker models.")
    if not offers_effort(selected, effort, active):
        raise ValueError("The selected model does not offer this effort.")
    target = model or choice.model
    return Choice(value_of(active, target), active, target)


def apply_input_limits(engine, choice: Choice | None) -> None:
    """Bind approved account metadata from the source catalog without a second lookup."""
    from ..ai_sources import PlanModel
    from ..plan_limits import bind_plan_limits

    inputs = {}
    outputs = {}
    output = None
    if choice and choice.source.kind == "plan":
        for model in choice.source.models:
            if isinstance(model, PlanModel):
                if model.max_input is not None:
                    inputs[model.id] = model.max_input
                if model.plan_max_output is not None:
                    output = model.plan_max_output
                if model.output is not None:
                    outputs[model.id] = model.output
    bind_plan_limits(engine, inputs, output, outputs)


def apply_effort(
    engine,
    effort: str,
    model: SourceModel | None,
    *,
    worker: bool = False,
    source: AiSource | None = None,
) -> None:
    """Never modify a shared client or a saved profile. Restore defaults after an override."""
    from ..ai_sources import PlanModel
    from ..model_reasoning import reasoning_client_options

    if not offers_effort(model, effort, source):
        raise ValueError("The selected model does not offer this effort.")
    if engine is None:
        if effort:
            raise ValueError("This session cannot set reasoning effort.")
        return
    previous = getattr(engine, "_owl_effort_clients", None)
    if previous is not None:
        if engine.client is previous[1]:
            engine.client = previous[0]
        engine._owl_effort_clients = None
    # Plan workers use the provider default when no effort was requested. The
    # main Owl can keep a saved effort only while the current route offers it.
    use_default = False
    if isinstance(model, PlanModel) and not effort:
        saved = getattr(getattr(engine, "client", None), "reasoning_effort", None)
        # Compare client values: a picker level can have a different wire name.
        use_default = worker or (
            bool(saved)
            and all(reasoning_client_options(level)[0] != saved for level in model.efforts)
        )
    if effort or use_default:
        selected = copy.copy(engine.client)
        selected.reasoning_effort, selected.enable_thinking = reasoning_client_options(
            effort or None
        )
        engine._owl_effort_clients = (engine.client, selected)
        engine.client = selected
