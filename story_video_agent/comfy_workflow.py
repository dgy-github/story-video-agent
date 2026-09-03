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


def build_minimax_h3_workflow(*, prompt: str, seed: int = 0, width: int = 864,
                              height: int = 480, length: int = 124, fps: float = 24.0,
                              turbo: bool = True) -> dict[str, Any]:
    """Build the installed MiniMax H3 ComfyUI T2V graph.

    This only constructs the API payload; execution remains owned by
    :class:`ComfyUIAdapter`. Defaults match the deployment's 5-second 480p
    profile (124 frames at 24fps). Model names are explicit so a misconfigured
    server fails at submission instead of silently using another checkpoint.
    """
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must not be blank")
    for name, value, minimum in (("width", width, 64), ("height", height, 64), ("length", length, 1)):
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            raise ValueError(f"{name} out of range")
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise ValueError("seed out of range")
    if not isinstance(fps, (int, float)) or isinstance(fps, bool) or fps <= 0:
        raise ValueError("fps must be positive")
    if not isinstance(turbo, bool):
        raise ValueError("turbo must be boolean")
    model_ref = ["15", 0] if turbo else ["1", 0]
    graph: dict[str, Any] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "minimax_h3_fl2va_pruned_int8_convrot.safetensors", "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors", "type": "minimax", "device": "cpu"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_video_vae_fp16.safetensors"}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"}},
        "5": {"class_type": "MiniMaxH3ImageToVideo", "inputs": {"clip": ["2", 0], "vae": ["3", 0], "prompt": prompt, "width": width, "height": height, "length": length}},
        "6": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
        "7": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "res_multistep"}},
        "8": {"class_type": "BasicScheduler", "inputs": {"model": model_ref, "scheduler": "simple", "steps": 8 if turbo else 20, "denoise": 1.0}},
        "9": {"class_type": "BasicGuider", "inputs": {"model": model_ref, "conditioning": ["5", 0]}},
        "10": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["6", 0], "guider": ["9", 0], "sampler": ["7", 0], "sigmas": ["8", 0], "latent_image": ["5", 1]}},
        "11": {"class_type": "VAEDecode", "inputs": {"samples": ["10", 0], "vae": ["3", 0]}},
        "12": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["10", 0], "vae": ["4", 0]}},
        "13": {"class_type": "CreateVideo", "inputs": {"images": ["11", 0], "audio": ["12", 0], "fps": float(fps), "bit_depth": 8}},
        "14": {"class_type": "SaveVideo", "inputs": {"video": ["13", 0], "filename_prefix": "video/MiniMax_H3", "format": "auto", "codec": "auto"}},
    }
    if turbo:
        graph["15"] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors", "strength_model": 1.0}}
    return graph
