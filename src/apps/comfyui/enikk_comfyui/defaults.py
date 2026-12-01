"""The default text-to-image workflow (ADR-0060 §4): the owner's Qwen-Image 2.1 models,
with optional reference images given to the text encoder."""

from __future__ import annotations

from typing import Any

from enikk_kernel.models import FrozenModel


class DefaultModels(FrozenModel):
    unet: str
    clip: str
    clip_type: str
    vae: str
    steps: int
    cfg: float
    sampler: str
    scheduler: str


class GenerateRequest(FrozenModel):
    prompt: str
    negative_prompt: str
    width: int
    height: int
    steps: int
    cfg: float
    seed: int
    references: tuple[str, ...] = ()
    """ComfyUI input image names (from an upload), in order."""


def default_workflow(models: DefaultModels, request: GenerateRequest) -> dict[str, Any]:
    """The API-format graph. With references, the latent is the encoder's (sized like
    the first reference); without, an empty latent of width x height."""
    encode_inputs: dict[str, Any] = {
        "clip": ["2", 0],
        "prompt": request.prompt,
        "negative_prompt": request.negative_prompt,
        "resolution": max(request.width, request.height),
        "vae": ["3", 0],
    }
    graph: dict[str, Any] = {
        "1": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": models.unet, "weight_dtype": "default"},
        },
        "2": {
            "class_type": "CLIPLoader",
            "inputs": {"clip_name": models.clip, "type": models.clip_type},
        },
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": models.vae}},
        "4": {"class_type": "TextEncodeQwenImage21", "inputs": encode_inputs},
    }
    for index, image in enumerate(request.references, start=1):
        node = str(100 + index)
        graph[node] = {"class_type": "LoadImage", "inputs": {"image": image}}
        encode_inputs[f"images.image_{index}"] = [node, 0]
    if request.references:
        latent: list[Any] = ["4", 2]
    else:
        graph["5"] = {
            "class_type": "EmptySD3LatentImage",
            "inputs": {"width": request.width, "height": request.height, "batch_size": 1},
        }
        latent = ["5", 0]
    graph["6"] = {
        "class_type": "KSampler",
        "inputs": {
            "model": ["1", 0],
            "seed": request.seed,
            "steps": request.steps,
            "cfg": request.cfg,
            "sampler_name": models.sampler,
            "scheduler": models.scheduler,
            "positive": ["4", 0],
            "negative": ["4", 1],
            "latent_image": latent,
            "denoise": 1.0,
        },
    }
    graph["7"] = {"class_type": "VAEDecode", "inputs": {"samples": ["6", 0], "vae": ["3", 0]}}
    graph["8"] = {
        "class_type": "SaveImage",
        "inputs": {"images": ["7", 0], "filename_prefix": "enikk"},
    }
    return graph
