"""Configuration loader for the Kids Story Publishing Pipeline.

Uses PyYAML when installed; otherwise a built-in minimal YAML parser
(enough for this project's config.yaml). Zero hard dependencies.
"""
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("PIPELINE_DATA_DIR", PROJECT_ROOT / "data"))


def load_config(config_path: str | None = None) -> dict:
    """Load config.yaml, overlay .env values, apply defaults."""
    path = Path(config_path) if config_path else PROJECT_ROOT / "config.yaml"
    cfg = {}
    if path.exists():
        cfg = _load_yaml(path.read_text(encoding="utf-8"))

    env = _load_dotenv(PROJECT_ROOT / ".env")

    cfg["ollama"] = {
        "host": env.get("OLLAMA_HOST", cfg.get("ollama", {}).get("host", "http://localhost:11434")),
        "model": env.get("OLLAMA_MODEL", cfg.get("ollama", {}).get("model", "llama3.1:8b")),
        "temperature": cfg.get("ollama", {}).get("temperature", 0.8),
        "max_tokens": cfg.get("ollama", {}).get("max_tokens", 4096),
        # Per-request timeout. Large CPU models (qwen2.5:14b) can take more
        # than 10 minutes for a single long call (outline with a big prompt).
        "timeout": int(env.get("OLLAMA_TIMEOUT",
                               cfg.get("ollama", {}).get("timeout", 1800))),
        # Context window: writer prompts (rules + outline + chapter text)
        # exceed Ollama's small 2k default, which silently truncates them.
        "num_ctx": int(env.get("OLLAMA_NUM_CTX",
                                cfg.get("ollama", {}).get("num_ctx", 8192))),
    }
    cfg["search"] = {
        "provider": env.get("SEARCH_PROVIDER", cfg.get("search", {}).get("provider", "auto")),
        "tavily_key": env.get("TAVILY_API_KEY", ""),
        "serper_key": env.get("SERPER_API_KEY", ""),
    }
    cfg["images"] = {
        "model_id": env.get("SD_MODEL_ID", cfg.get("images", {}).get("model_id",
                  "stabilityai/stable-diffusion-xl-base-1.0")),
        "enabled": env.get("IMAGES_ENABLED", str(cfg.get("images", {}).get("enabled", True))).lower() == "true",
        "device": env.get("SD_DEVICE", cfg.get("images", {}).get("device", "auto")),
        "steps": int(env.get("SD_STEPS", cfg.get("images", {}).get("steps", 30))),
        "guidance": float(env.get("SD_GUIDANCE", cfg.get("images", {}).get("guidance", 7.5))),
        "negative_prompt": cfg.get("images", {}).get("negative_prompt",
            "text, watermark, logo, signature, blurry, deformed hands, extra fingers, "
            "dark, scary, grotesque, photorealistic"),
    }
    story = cfg.get("story", {})
    cfg["story"] = {
        "audience": story.get("audience", "children aged 9-12 (middle grade)"),
        "min_words": int(story.get("min_words", 2000)),
        "dialogue_share_min": float(story.get("dialogue_share_min", 0.25)),
        "chapters": int(story.get("chapters", 6)),
        "chapter_target_words": int(story.get("chapter_target_words", 420)),
        "language": story.get("language", "English"),
        "author": env.get("BOOK_AUTHOR", story.get("author", "Jayalakshmi B")),
        "author_bio": story.get("author_bio", "Jayalakshmi B is a storyteller who writes warm, fast-moving contemporary adventures for curious kids aged 9-12. Her stories put children at the center of today's world, solving real problems with courage, friendship and cleverness."),
        "dedication": story.get("dedication", "For every child who looks up and asks why - this story is for you."),
    }
    quality = cfg.get("quality", {})
    cfg["quality"] = {
        "story_gate": int(env.get("QUALITY_STORY_GATE", quality.get("story_gate", 75))),
        "winner_gate": int(env.get("QUALITY_WINNER_GATE", quality.get("winner_gate", 72))),
        "max_revisions": int(quality.get("max_revisions", 2)),
    }
    paths = cfg.get("paths", {})
    cfg["paths"] = {
        "stories": DATA_DIR / paths.get("stories", "stories"),
        "winners": DATA_DIR / paths.get("winners", "winners"),
        "books": DATA_DIR / paths.get("books", "books"),
        "logs": DATA_DIR / paths.get("logs", "logs"),
    }
    return cfg


def ensure_dirs(cfg: dict) -> None:
    for d in cfg["paths"].values():
        d.mkdir(parents=True, exist_ok=True)


def _load_yaml(text: str) -> dict:
    """PyYAML if available, else a minimal parser for simple nested mappings."""
    try:
        import yaml
        return yaml.safe_load(text) or {}
    except ImportError:
        return _mini_yaml(text)


def _mini_yaml(text: str) -> dict:
    root: dict = {}
    stack = [(-1, root)]  # (indent, container)
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        key, sep, value = raw.strip().partition(":")
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        value = value.strip()
        if not sep:
            parent[key] = {}
            stack.append((indent, parent[key]))
        elif not value:  # nested block follows
            parent[key] = {}
            stack.append((indent, parent[key]))
        else:
            if " #" in value:  # strip trailing comment outside quotes
                in_q, cut = False, len(value)
                for i, ch in enumerate(value):
                    if ch in "\"'":
                        in_q = not in_q
                    elif ch == "#" and not in_q and value[i - 1] == " ":
                        cut = i
                        break
                value = value[:cut].strip()
            if value.startswith(("\"", "'")) and value.endswith(value[0]):
                value = value[1:-1]
            elif value.lower() in ("true", "false"):
                value = value.lower() == "true"
            else:
                try:
                    value = int(value)
                except ValueError:
                    try:
                        value = float(value)
                    except ValueError:
                        pass
            parent[key] = value
    return root


def _load_dotenv(path: Path) -> dict:
    """Minimal .env parser (KEY=VALUE lines)."""
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                env[key.strip()] = value.strip()
    # Real environment variables win over .env
    env.update({k: v for k, v in os.environ.items()
                if k in ("OLLAMA_HOST", "OLLAMA_MODEL", "TAVILY_API_KEY", "SERPER_API_KEY",
                         "SD_MODEL_ID", "SD_DEVICE", "IMAGES_ENABLED", "BOOK_AUTHOR",
                         "SEARCH_PROVIDER", "HF_TOKEN",
                         "QUALITY_STORY_GATE", "QUALITY_WINNER_GATE")})
    return env
