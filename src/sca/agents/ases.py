"""Run one ASES turn in the task sandbox and translate its JSONL events."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from sca.agents.live import activity_start
from sca.agents.pi import KEY_ENV
from sca.core.errors import AgentTurnError, SandboxError
from sca.core.interfaces import SandboxProvider, closing_stream
from sca.core.models import AgentContext, AgentEvent, ExecExit, Mount, SandboxAdditions, tail

if TYPE_CHECKING:
    from sca.agents.docker_node import DockerNodeRuntime

ASES_SRC = "/opt/sca-ases/src"
PROMPT_ENV = "SCA_PROMPT"


class AsesBackend:
    name = "ases"
    state_transport = "mount"

    def __init__(
        self, default_model: str, ases_src_dir: Path | None = None, *,
        sandbox_image: str = "sca-sandbox-pi:latest", mode: Literal["edit", "qa"] = "edit",
        window: int = 200_000, docker_runtime: DockerNodeRuntime | None = None,
    ) -> None:
        self.default_model = default_model
        self.ases_src_dir = ases_src_dir
        self.sandbox_image = sandbox_image
        self.mode = mode
        self.window = window
        self.docker_runtime = docker_runtime

    def _source_dir(self) -> Path:
        if self.ases_src_dir is not None:
            source = self.ases_src_dir.expanduser().resolve()
            if source.is_dir():
                return source
        raise AgentTurnError(
            "ASES backend is unavailable. Set SCA_ASES_SRC_DIR (ases_src_dir) "
            "to the ASES src directory."
        )

    def sandbox_additions(self, ctx: AgentContext) -> SandboxAdditions:
        source = self._source_dir()
        mounts = [Mount(source=str(source), target=ASES_SRC, read_only=True)]
        if self.state_transport == "mount":
            home = Path(ctx.agent_home_host)
            home.mkdir(parents=True, exist_ok=True)
            mounts.append(Mount(source=str(home.resolve()), target=ctx.agent_home))
        return SandboxAdditions(mounts=mounts, env={"HOME": ctx.agent_home})

    async def run_turn(
        self, sandbox: SandboxProvider, sandbox_id: str, ctx: AgentContext, prompt: str,
        *, session_id: str | None, timeout_s: float,
    ) -> AsyncIterator[AgentEvent]:
        self._source_dir()
        key = ctx.model_api_key
        if not ctx.model_base_url or not key:
            raise AgentTurnError("ASES requires model_base_url and model_api_key")
        if session_id is not None and (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", session_id) or key in session_id
        ):
            raise AgentTurnError("Invalid ASES session ID")

        window = self.window
        if ctx.model_context_window is not None:
            window = min(window, ctx.model_context_window)
        pi_bin = self.docker_runtime.cli if self.docker_runtime is not None and ctx.image else "pi"
        argv = ["python3.12", "-m", "ases", "solve", "--workdir", ctx.workdir,
                "--prompt-env", PROMPT_ENV, "--mode", self.mode, "--window", str(window),
                "--upstream-base-url", ctx.model_base_url, "--api-key-env", KEY_ENV,
                "--model", ctx.model or self.default_model, "--pi-bin", pi_bin,
                "--state-dir", f"{ctx.agent_home}/ases", "--events", "-"]
        if session_id is not None:
            argv.extend(["--session-id", session_id])
        # Keep the working tree out of the module search path for the ASES launcher.
        env = {"HOME": ctx.agent_home, "PYTHONPATH": ASES_SRC, "PYTHONSAFEPATH": "1",
               PROMPT_ENV: prompt, KEY_ENV: key}

        # Activity details can themselves contain serialized JSON.
        secrets = dict.fromkeys((json.dumps(key)[1:-1], json.dumps(key, ensure_ascii=False)[1:-1], key))

        def redact(value: str) -> str:
            for secret in secrets:
                value = value.replace(secret, "[REDACTED]")
            return value

        result = error = final = None
        stderr = ""
        try:
            stream = sandbox.exec(sandbox_id, argv, workdir=ctx.workdir, env=env, timeout_s=timeout_s)
            async with closing_stream(stream):
                async for output in stream:
                    if isinstance(output, ExecExit):
                        result = output
                        continue
                    if output.stream == "stderr":
                        stderr = tail(f"{stderr}\n{redact(output.text)}".lstrip("\n"))
                        continue
                    try:
                        event = json.loads(output.text)
                    except (ValueError, RecursionError):
                        continue
                    match event:
                        case {"type": "session_started", "session_id": str(sid)}:
                            yield AgentEvent(type="session_started", data={"session_id": redact(sid)})
                        case {"type": "activity", "kind": "command" | "bash", "detail": str(command)}:
                            yield AgentEvent(type="command", data={
                                "command": redact(command), "exit_code": None, "output_tail": "",
                            })
                        case {"type": "activity", "kind": str(kind), "detail": str(detail)}:
                            yield activity_start(redact(kind), redact(detail))
                        case {"type": "usage"}:
                            usage = {field: event.get(field, 0) for field in (
                                "input_tokens", "cached_input_tokens", "output_tokens",
                            )}
                            if all(type(value) is int and value >= 0 for value in usage.values()):
                                yield AgentEvent(type="usage", data=usage)
                        case {"type": "message", "text": str(message)}:
                            yield AgentEvent(type="message", data={"text": redact(message)})
                        case {"type": "turn_completed", "final_message": str(message)}:
                            final = redact(message)
                        case {"type": "error"}:
                            message = event.get("message")
                            error = tail(redact(message)) if isinstance(message, str) else ""
        except SandboxError as exc:
            raise AgentTurnError(f"ASES sandbox execution failed: {tail(redact(str(exc)))}") from None

        if result is None:
            failure = "missing exit status"
        elif result.timed_out:
            failure = "timed out"
        elif result.exit_code:
            failure = {3: "budget exhausted", 4: "context window exceeded"}.get(
                result.exit_code, f"exit code {result.exit_code}",
            )
        elif error is not None:
            failure = "reported an error"
        elif final is None:
            failure = "missing turn_completed event"
        else:
            yield AgentEvent(type="turn_completed", data={"final_message": final})
            return

        detail = error or stderr
        raise AgentTurnError(f"ASES turn failed ({failure})" + (f": {detail}" if detail else ""))
