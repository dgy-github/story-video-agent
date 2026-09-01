"""Small API-format workflow builder for self-hosted ComfyUI video nodes."""
from __future__ import annotations
from typing import Any


def build_video_workflow(*, prompt: str, negative_prompt: str = "", image_filename: str | None = None,
                         frames: int = 81, width: int = 512, height: int = 512, seed: int = 0) -> dict[str, Any]:
    """Build a provider-neutral ComfyUI API graph.

    Node class names are intentionally configurable at the deployment layer; this
    default graph uses ComfyUI's common LoadImage/CLIPTextEncode/SaveAnimatedWEBP
    shape and is validated before submission. It is a workflow intent, not a
    claim that a particular checkpoint or custom video node is installed.
    """
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must not be blank")
    if not isinstance(frames, int) or isinstance(frames, bool) or not 1 <= frames <= 4096:
        raise ValueError("frames out of range")
    if not isinstance(width, int) or not isinstance(height, int) or width < 64 or height < 64:
        raise ValueError("dimensions out of range")
    graph: dict[str, Any] = {
        "1": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["4", 1]}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": negative_prompt, "clip": ["4", 1]}},
        "3": {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": frames}},
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "VIDEO_CHECKPOINT_CONFIGURED_ON_SERVER.safetensors"}},
        "5": {"class_type": "KSampler", "inputs": {"seed": seed, "steps": 20, "cfg": 7, "model": ["4", 0], "positive": ["1", 0], "negative": ["2", 0], "latent_image": ["3", 0]}},
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["4", 2]}},
        "7": {"class_type": "SaveAnimatedWEBP", "inputs": {"filename_prefix": "story_video", "images": ["6", 0], "fps": 16}},
    }
    if image_filename is not None:
        if not isinstance(image_filename, str) or not image_filename or ".." in image_filename:
            raise ValueError("invalid input image filename")
        graph["0"] = {"class_type": "LoadImage", "inputs": {"image": image_filename}}
    return graph
