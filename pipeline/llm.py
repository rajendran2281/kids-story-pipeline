"""Ollama LLM client. Runs locally, no data leaves your server.
Uses requests when installed, else the standard library urllib."""
import json
import re
import time
import urllib.error
import urllib.request


class OllamaError(RuntimeError):
    pass


def _post_json(url: str, payload: dict, timeout: int) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError) as e:
        raise OllamaError(f"cannot reach {url}: {e}") from e
    except urllib.error.HTTPError as e:
        raise OllamaError(f"HTTP {e.code} from {url}: {e.read()[:200]}") from e


class LLM:
    def __init__(self, cfg: dict):
        self.host = cfg["ollama"]["host"].rstrip("/")
        self.model = cfg["ollama"]["model"]
        self.temperature = cfg["ollama"]["temperature"]
        self.max_tokens = cfg["ollama"]["max_tokens"]
        self.timeout = cfg["ollama"]["timeout"]
        self.num_ctx = cfg["ollama"].get("num_ctx", 8192)
        self.repeat_penalty = cfg["ollama"].get("repeat_penalty", 1.15)
        self.top_p = cfg["ollama"].get("top_p", 0.9)

    def chat(self, system: str, user: str, temperature: float | None = None,
             json_mode: bool = False) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "stream": False,
            "options": {
                "temperature": self.temperature if temperature is None else temperature,
                "num_predict": self.max_tokens,
                # full context so long writer prompts are never truncated
                "num_ctx": self.num_ctx,
                # repeat_penalty: pushes the model off repeated stock phrases
                # (the #1 quality complaint on small CPU models). 1.0 = off,
                # 1.1-1.3 is the useful range; too high breaks prose.
                "repeat_penalty": self.repeat_penalty,
                "top_p": self.top_p,
            },
        }
        if json_mode:
            payload["format"] = "json"
        # One automatic retry on a timed-out/unreachable model: a large CPU
        # model can stall on a single call without being broken, and losing
        # an hour of writing to one slow request is unacceptable.
        result = None
        for attempt in range(2):
            try:
                result = _post_json(f"{self.host}/api/chat", payload, self.timeout)
                break
            except OllamaError as e:
                retryable = ("timed out" in str(e)) or ("cannot reach" in str(e))
                if attempt == 0 and retryable:
                    time.sleep(15)
                    continue
                raise
        content = result.get("message", {}).get("content", "")
        if not content:
            raise OllamaError(f"empty response from model {self.model}")
        return content.strip()

    def healthy(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self.host}/api/tags", timeout=5) as r:
                return r.status == 200
        except Exception:
            return False

    def json_chat(self, system: str, user: str, temperature: float | None = None) -> dict:
        """Chat asking for JSON; falls back to extracting the first JSON object."""
        raw = self.chat(system, user, temperature=temperature, json_mode=True)
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            if m:
                return json.loads(m.group(0))
            raise OllamaError(f"model returned unparseable JSON: {raw[:200]}")
