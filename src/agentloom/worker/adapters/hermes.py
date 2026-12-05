"""Hermes Agent adapter (HTTP OpenAI-compatible API with CLI fallback).

Supports per-thread / node-default model and reasoning effort selection:
* HTTP API (``hermes-api``):
  - Discovers configured models and providers via ``GET /api/model/options?include_unconfigured=false``
  - Sends ``"model": "<id>"`` + ``"provider": "<slug>"`` when a model override is set,
    otherwise ``"model": "hermes-agent"`` (gateway default)
  - Sends ``"model_options": {"reasoning_effort": "<level>"}`` when an effort override is set
* CLI fallback (``hermes-cli``):
  - Passes ``-m <model>`` and ``--reasoning <level>`` to ``hermes chat``
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Optional

import httpx

from agentloom.worker.adapters import BaseAdapter, RunContext, RunResult, StreamCallback
from agentloom.worker.adapters.openai_compat import call_openai_chat

log = logging.getLogger("agentloom.worker.hermes")

EFFORT_ORDER = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"]
DEFAULT_EFFORTS = ["low", "medium", "high"]
_VALID_EFFORTS = frozenset(EFFORT_ORDER)


def _efforts_for_model(model_id: str, model_caps: Optional[dict] = None) -> list[str]:
    """Return official supported reasoning effort levels for a given model."""
    if isinstance(model_caps, dict) and model_caps.get("reasoning") is False:
        return []
    m = (model_id or "").strip().lower()
    base = m.rsplit("/", 1)[-1]
    if base.startswith(("gpt-6", "gpt-5", "codex", "o1", "o3", "o4")):
        return ["low", "medium", "high", "xhigh", "max"]
    if "deepseek" in base:
        return ["none", "low", "medium", "high"]
    if "claude" in base:
        return ["low", "medium", "high", "max"]
    return list(DEFAULT_EFFORTS)


def load_hermes_env(env_path: str = "~/.hermes/.env") -> dict[str, str]:
    result: dict[str, str] = {}
    expanded = os.path.expanduser(env_path)
    if not os.path.isfile(expanded):
        return result
    try:
        with open(expanded, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                result[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return result


def _parse_model_options(payload: dict) -> tuple[list[dict], dict[str, str], str, str]:
    """Parse Hermes ``GET /api/model/options`` into (models, model_providers, default_model, default_provider)."""
    models: list[dict] = [{"id": "", "label": "默认"}]
    seen: set[str] = set()
    model_providers: dict[str, str] = {}
    default_provider = ""

    providers = payload.get("providers") if isinstance(payload, dict) else None
    if isinstance(providers, list):
        for p in providers:
            if not isinstance(p, dict):
                continue
            slug = str(p.get("slug") or p.get("name") or "").strip()
            if p.get("is_current") and slug:
                default_provider = slug
            elif not default_provider and slug:
                default_provider = slug
            p_models = p.get("models") or []
            p_caps = p.get("capabilities") if isinstance(p.get("capabilities"), dict) else {}
            if not isinstance(p_models, list):
                continue
            for m in p_models:
                mid = str(m.get("id") if isinstance(m, dict) else m or "").strip()
                if not mid:
                    continue
                if slug and mid not in model_providers:
                    model_providers[mid] = slug
                if mid not in seen:
                    seen.add(mid)
                    entry: dict = {
                        "id": mid,
                        "label": mid,
                        "efforts": _efforts_for_model(mid, p_caps.get(mid)),
                    }
                    if slug:
                        entry["desc"] = slug
                    models.append(entry)

    default_model = str((payload or {}).get("model") or "").strip() if isinstance(payload, dict) else ""
    if default_model and default_model not in seen:
        seen.add(default_model)
        models.append({"id": default_model, "label": default_model, "efforts": _efforts_for_model(default_model)})
    if not default_provider and isinstance(payload, dict):
        default_provider = str(payload.get("provider") or "").strip()

    return models, model_providers, default_model, default_provider


class HermesAdapter(BaseAdapter):
    adapter_name = "hermes-api"

    def __init__(
        self,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        hermes_env: str = "~/.hermes/.env",
        hermes_bin: str = "hermes",
        model: str = "",
        effort: str = "",
        system_prompt: str = "",
        timeout: int = 300,
        discover_models: bool = True,
    ):
        env_vars = load_hermes_env(hermes_env)
        resolved_url = (api_url or os.environ.get("HERMES_API_URL") or "").strip()
        if not resolved_url and env_vars.get("API_SERVER_ENABLED", "").lower() in ("true", "1", "yes"):
            port = env_vars.get("API_SERVER_PORT", "8642")
            resolved_url = f"http://127.0.0.1:{port}"

        self.api_url = resolved_url.rstrip("/") if resolved_url else None
        self.api_key = (api_key or os.environ.get("HERMES_API_KEY") or env_vars.get("API_SERVER_KEY") or "").strip() or None
        self.hermes_bin = hermes_bin
        self.default_model = (model or "").strip()
        self.default_effort = self._normalize_effort(effort)
        self.default_system_prompt = (system_prompt or "").strip()
        self.timeout = timeout
        self.adapter_name = "hermes-api" if self.api_url else "hermes-cli"

        self._discovered_models: list[dict] = [{"id": "", "label": "默认"}]
        self._model_providers: dict[str, str] = {}
        self._gateway_default_model: str = ""
        self._default_provider: str = ""
        self._discover_enabled: bool = bool(discover_models)
        self._models_discovered: bool = False
        self._last_discover_at: float = 0.0

        if self._discover_enabled and self.api_url:
            self._discover_models_sync()

    @staticmethod
    def _normalize_effort(value: Optional[str]) -> str:
        norm = str(value or "").strip().lower()
        return norm if norm in _VALID_EFFORTS else ""

    def _auth_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _apply_model_options(self, data: dict) -> None:
        models, providers, gw_model, gw_provider = _parse_model_options(data)
        self._discovered_models = models
        self._model_providers = providers
        self._gateway_default_model = gw_model
        self._default_provider = gw_provider
        if len(models) > 1 or providers or gw_model:
            self._models_discovered = True

    def _discover_models_sync(self, timeout: float = 3.0) -> None:
        if not self.api_url:
            return
        self._last_discover_at = time.monotonic()
        url = f"{self.api_url}/api/model/options?include_unconfigured=false"
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.get(url, headers=self._auth_headers())
                if resp.status_code != 200:
                    log.debug("Hermes model options discovery HTTP %s", resp.status_code)
                    return
                data = resp.json()
        except Exception as exc:
            log.debug("Hermes model options discovery skipped: %s", exc)
            return
        self._apply_model_options(data)

    async def _ensure_models_discovered(self) -> None:
        if not self._discover_enabled or not self.api_url or self._models_discovered:
            return
        if time.monotonic() - self._last_discover_at < 5.0:
            return
        self._last_discover_at = time.monotonic()
        url = f"{self.api_url}/api/model/options?include_unconfigured=false"
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(url, headers=self._auth_headers())
                if resp.status_code != 200:
                    return
                data = resp.json()
        except Exception as exc:
            log.debug("Hermes async model options discovery skipped: %s", exc)
            return
        self._apply_model_options(data)

    def _models_list(self) -> list[dict]:
        models = list(self._discovered_models)
        seen = {m.get("id") for m in models}
        for mid in (self.default_model, self._gateway_default_model):
            if mid and mid not in seen:
                seen.add(mid)
                models.append({"id": mid, "label": mid, "efforts": _efforts_for_model(mid)})
        return models

    def _supported_efforts_union(self, models: list[dict]) -> list[str]:
        found: set[str] = set()
        for m in models:
            if m.get("id") and isinstance(m.get("efforts"), list):
                found.update(m["efforts"])
        if not found:
            return list(DEFAULT_EFFORTS)
        return [e for e in EFFORT_ORDER if e in found]

    def _allowed_efforts_for(self, model: str) -> list[str]:
        target = model or self.default_model or self._gateway_default_model
        if target:
            for m in self._discovered_models:
                if m.get("id") == target and isinstance(m.get("efforts"), list):
                    return m["efforts"]
            return _efforts_for_model(target)
        return list(EFFORT_ORDER)

    def capabilities(self) -> dict:
        if (
            self._discover_enabled
            and self.api_url
            and not self._models_discovered
            and (time.monotonic() - self._last_discover_at >= 5.0)
        ):
            self._discover_models_sync(timeout=2.0)
        models = self._models_list()
        return {
            "models": models,
            "efforts": self._supported_efforts_union(models),
            "features": ["stream_text", "settings"],
            "defaults": {
                "model": self.default_model or self._gateway_default_model,
                "effort": self.default_effort,
            },
        }

    def build_meta(self) -> dict:
        return {
            "backend": self.adapter_name,
            "model": self.default_model or self._gateway_default_model or "hermes-agent",
        }

    def _effective(self, settings: Optional[dict]) -> dict[str, str]:
        s = settings if isinstance(settings, dict) else {}
        model = str(s.get("model") or self.default_model or "").strip()
        effort = self._normalize_effort(s.get("effort") or self.default_effort)
        if effort and effort not in self._allowed_efforts_for(model):
            effort = ""
        system_prompt = str(s.get("system_prompt") or self.default_system_prompt or "").strip()
        return {
            "model": model,
            "effort": effort,
            "system_prompt": system_prompt,
        }

    def _provider_for_model(self, model: str) -> str:
        if not model:
            return ""
        return self._model_providers.get(model) or self._default_provider

    def _build_api_payload(
        self,
        prompt: str,
        thread_id: str,
        *,
        model: str = "",
        effort: str = "",
        system_prompt: str = "",
    ) -> dict:
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload: dict = {
            "model": model or "hermes-agent",
            "messages": messages,
            "user": f"agentloom:{thread_id}",
        }
        if model and model != "hermes-agent":
            provider = self._provider_for_model(model)
            if provider:
                payload["provider"] = provider
        norm_effort = self._normalize_effort(effort)
        if norm_effort:
            payload["model_options"] = {"reasoning_effort": norm_effort}
        return payload

    def _build_cli_cmd(self, prompt: str, *, model: str = "", effort: str = "") -> list[str]:
        cmd = [self.hermes_bin, "chat", "-q", prompt, "-Q"]
        if model and model != "hermes-agent":
            cmd.extend(["-m", model])
        norm_effort = self._normalize_effort(effort)
        if norm_effort:
            cmd.extend(["--reasoning", norm_effort])
        return cmd

    async def _call_api(
        self,
        prompt: str,
        thread_id: str,
        on_chunk: Optional[StreamCallback] = None,
        *,
        model: str = "",
        effort: str = "",
        system_prompt: str = "",
    ) -> Optional[str]:
        payload = self._build_api_payload(
            prompt,
            thread_id,
            model=model,
            effort=effort,
            system_prompt=system_prompt,
        )
        return await call_openai_chat(
            f"{self.api_url}/v1/chat/completions",
            self._auth_headers(),
            payload,
            self.timeout,
            on_chunk=on_chunk,
        )

    async def _call_cli(
        self,
        prompt: str,
        on_chunk: Optional[StreamCallback] = None,
        *,
        model: str = "",
        effort: str = "",
    ) -> Optional[str]:
        cmd = self._build_cli_cmd(prompt, model=model, effort=effort)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=self.timeout)
            out = stdout.decode("utf-8", errors="replace").strip()
            if proc.returncode != 0:
                log.warning(f"Hermes CLI exited {proc.returncode}: {stderr.decode('utf-8', errors='replace')[:200]}")
            if out and on_chunk:
                await on_chunk(out)
            return out or None
        except asyncio.TimeoutError:
            log.warning(f"Hermes CLI timed out after {self.timeout}s")
            try:
                proc.kill()
            except Exception:
                pass
            return None
        except Exception as exc:
            log.error(f"Hermes CLI error: {exc}")
            return None

    async def invoke(
        self,
        prompt: str,
        thread_id: str,
        sender: str,
        raw_msg: dict,
        on_chunk: Optional[StreamCallback] = None,
    ) -> Optional[str]:
        await self._ensure_models_discovered()
        settings = raw_msg.get("settings") if isinstance(raw_msg, dict) else None
        eff = self._effective(settings)
        if self.api_url:
            res = await self._call_api(
                prompt,
                thread_id,
                on_chunk=on_chunk,
                model=eff["model"],
                effort=eff["effort"],
                system_prompt=eff["system_prompt"],
            )
            if res is not None:
                return res
            log.info("Hermes HTTP API unavailable, falling back to CLI...")
        return await self._call_cli(
            prompt,
            on_chunk=on_chunk,
            model=eff["model"],
            effort=eff["effort"],
        )

    async def run(self, ctx: RunContext) -> RunResult:
        started = time.monotonic()
        await self._ensure_models_discovered()
        eff = self._effective(ctx.settings or (ctx.raw_msg.get("settings") if isinstance(ctx.raw_msg, dict) else None))

        async def on_chunk(delta: str) -> None:
            if delta:
                await ctx.emit({"kind": "text", "delta": delta})

        reply: Optional[str] = None
        if self.api_url:
            reply = await self._call_api(
                ctx.prompt,
                ctx.thread_id,
                on_chunk=on_chunk,
                model=eff["model"],
                effort=eff["effort"],
                system_prompt=eff["system_prompt"],
            )
            if reply is None:
                log.info("Hermes HTTP API unavailable, falling back to CLI...")
        if reply is None:
            reply = await self._call_cli(
                ctx.prompt,
                on_chunk=on_chunk,
                model=eff["model"],
                effort=eff["effort"],
            )

        meta: dict = {
            "model": eff["model"] or self._gateway_default_model or "hermes-agent",
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
        if eff["effort"]:
            meta["effort"] = eff["effort"]
        if reply is None:
            return RunResult(text="", ok=False, error="backend failed or timed out", meta=meta)
        return RunResult(text=reply, ok=True, meta=meta)
