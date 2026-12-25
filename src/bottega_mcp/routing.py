"""Which model a request goes to, and which one it falls back to, by the configuration."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Settings
from .errors import ToolFailure
from .store import StoredMedia


@dataclass(frozen=True)
class Route:
    primary: str
    fallback: str | None


# The video tools, and the arguments that need a model of their own.
GENERATE_VIDEO = "generate_video"
EXTEND_VIDEO = "extend_video"
REMIX_VIDEO = "remix_video"
INPUT_LAST_FRAME = "last_frame"
REFERENCE_IMAGES = "reference_images"


def route_for(settings: Settings, *, quality: str | None, masked: bool) -> Route:
    if masked:
        if not settings.mask_model:
            raise ToolFailure("Masked edits are not enabled on this server. Edit without a mask instead.")
        return Route(settings.mask_model, _other(settings.mask_fallback_model, settings.mask_model))
    primary = settings.high_quality_model if quality == "high" else settings.default_model
    return Route(primary, _other(settings.fallback_model, primary))


def has_fallback(settings: Settings) -> bool:
    """Whether any request has a fallback model, so that a refused one can be sent to it."""
    return any(
        (
            settings.fallback_model,
            settings.mask_model and settings.mask_fallback_model,
            settings.video_model and settings.video_fallback_model,
            len(settings.video_last_frame_models) > 1,
            len(settings.video_reference_models) > 1,
        )
    )


def to_fallback(route: Route) -> Route:
    """The route of a request that the first model refused: its fallback alone."""
    if route.fallback is None:
        raise ToolFailure("No other model is configured for this request.")
    return Route(route.fallback, None)


def video_route(settings: Settings) -> Route:
    if not settings.video_model:
        raise ToolFailure("Video generation is not enabled on this server.")
    return Route(settings.video_model, _other(settings.video_fallback_model, settings.video_model))


# What each video capability is called in an error, and the setting that names its models.
CAPABILITIES: dict[str, tuple[str, str]] = {
    INPUT_LAST_FRAME: ("a last frame (last_frame)", "BOTTEGA_MCP_VIDEO_LAST_FRAME_MODELS"),
    REFERENCE_IMAGES: ("reference images (reference_images)", "BOTTEGA_MCP_VIDEO_REFERENCE_MODELS"),
    EXTEND_VIDEO: ("extending a video (extend_video)", "BOTTEGA_MCP_VIDEO_EXTEND_MODELS"),
    REMIX_VIDEO: ("remixing a video (remix_video)", "BOTTEGA_MCP_VIDEO_REMIX_MODELS"),
}


def capability_models(settings: Settings, capability: str) -> tuple[str, ...]:
    return {
        INPUT_LAST_FRAME: settings.video_last_frame_models,
        REFERENCE_IMAGES: settings.video_reference_models,
        EXTEND_VIDEO: settings.video_extend_models,
        REMIX_VIDEO: settings.video_remix_models,
    }[capability]


def not_offered(capability: str) -> ToolFailure:
    what, setting = CAPABILITIES[capability]
    return ToolFailure(f"This server does not offer {what}: no video model for it is configured ({setting}).")


def capability_route(settings: Settings, capability: str) -> Route:
    """The models a request that needs `capability` goes to: the first, then the second as its fallback.

    Never a model without the capability: without one, the request fails with an error naming it.
    """
    models = capability_models(settings, capability)
    if not models:
        raise not_offered(capability)
    return Route(models[0], models[1] if len(models) > 1 else None)


def generation_route(settings: Settings, *, last_frame: bool, references: bool) -> Route:
    """The route of a generate_video call: the video model, or the models of the capability it uses."""
    if last_frame:
        return capability_route(settings, INPUT_LAST_FRAME)
    if references:
        return capability_route(settings, REFERENCE_IMAGES)
    return video_route(settings)


def source_route(settings: Settings, capability: str, source: StoredMedia) -> Route:
    """The route of a call that extends or remixes the video `source`: the gateway does it with the model
    that made the video, so it has no fallback, and it is refused when that model lacks the capability."""
    models = capability_models(settings, capability)
    if not models:
        raise not_offered(capability)
    if source.model not in models:
        what, setting = CAPABILITIES[capability]
        raise ToolFailure(
            f"Video {source.handle} was made with {source.model}, and this server does not offer {what} "
            f"for videos of that model ({setting})."
        )
    return Route(source.model, None)


def _other(fallback: str | None, primary: str) -> str | None:
    return fallback if fallback and fallback != primary else None
