import json

import pytest

from sca.agents.ases import PROMPT_ENV, AsesBackend
from sca.agents.pi import KEY_ENV
from sca.config import Settings
from sca.core.errors import AgentTurnError, SandboxError
from sca.core.models import AgentContext, ExecExit, ExecOutput, Mount
from sca.orchestration.worker import make_agent_backend

KEY = 'ephemeral-ases-key-"\\é'
SESSION = "ases-23a4e8f08d91"


class ScriptedSandbox:
    def __init__(self, transcript, *, exit_code=0, timed_out=False, stderr=""):
        self.transcript = transcript
        self.result = None if exit_code is None else ExecExit(exit_code=exit_code, timed_out=timed_out)
        self.stderr = stderr
        self.calls = []

    async def exec(self, sandbox_id, argv, **kwargs):
        self.calls.append((sandbox_id, argv, kwargs))
        for line in self.transcript.splitlines():
            yield ExecOutput(stream="stdout", text=line)
        if self.stderr:
            yield ExecOutput(stream="stderr", text=self.stderr)
        if self.result is not None:
            yield self.result


@pytest.fixture
def ctx(tmp_path):
    return AgentContext(task_id="task", agent_home_host=str(tmp_path / "agent"),
                        workdir="/repo", agent_home="/state",
                        model_base_url="http://gateway/v1", model_api_key=KEY)


async def collect(backend, sandbox, ctx, session_id=None):
    return [event async for event in backend.run_turn(
        sandbox, "sandbox", ctx, "prompt\nwith details", session_id=session_id, timeout_s=30,
    )]


async def test_turn_and_session_resume(tmp_path, ctx):
    backend = AsesBackend("default-model", tmp_path)
    transcript = "startup notice\n" + "\n".join(map(json.dumps, [
        {"type": "session_started", "session_id": SESSION},
        {"type": "activity", "kind": "read_symbol", "detail": f"reading {json.dumps(KEY, ensure_ascii=False)}"},
        {"type": "activity", "kind": "command", "detail": f"echo {KEY}"},
        {"type": "usage", "input_tokens": 720, "cached_input_tokens": 120, "output_tokens": 24},
        {"type": "message", "text": f"fixed {KEY}"},
        {"type": "turn_completed", "final_message": f"fixed {KEY}", "answer": KEY,
         "calls": 1, "cost_usd": 0.0001, "max_delivered_tokens": 744, "window": 200_000},
    ]))
    sandbox = ScriptedSandbox(transcript)
    events = await collect(backend, sandbox, ctx)
    assert [(event.type, event.data) for event in events] == [
        ("session_started", {"session_id": SESSION}),
        ("activity", {"operation": "read_symbol", "status": "started", "detail": 'reading "[REDACTED]"'}),
        ("command", {"command": "echo [REDACTED]", "exit_code": None, "output_tail": ""}),
        ("usage", {"input_tokens": 720, "cached_input_tokens": 120, "output_tokens": 24}),
        ("message", {"text": "fixed [REDACTED]"}),
        ("turn_completed", {"final_message": "fixed [REDACTED]"}),
    ]
    assert all(event.raw is None for event in events)

    sandbox_id, argv, options = sandbox.calls[0]
    assert sandbox_id == "sandbox"
    assert argv == ["python3.12", "-m", "ases", "solve", "--workdir", "/repo",
                    "--prompt-env", PROMPT_ENV, "--mode", "edit", "--window", "200000",
                    "--upstream-base-url", "http://gateway/v1", "--api-key-env", KEY_ENV,
                    "--model", "default-model", "--pi-bin", "pi", "--state-dir", "/state/ases",
                    "--events", "-"]
    env = options["env"]
    assert options["workdir"] == "/repo"
    assert options["timeout_s"] == 30
    assert env["PYTHONSAFEPATH"] == "1"
    assert env[PROMPT_ENV] == "prompt\nwith details"
    assert env[KEY_ENV] == KEY
    assert all(KEY not in value for name, value in env.items() if name != KEY_ENV)

    resumed = await collect(backend, sandbox, ctx, session_id=events[0].data["session_id"])
    assert resumed[0] == events[0]
    assert sandbox.calls[1][1] == [*argv, "--session-id", SESSION]


@pytest.mark.parametrize(("model_window", "expected_window"), [(8_000, "8000"), (16_000, "10000")])
async def test_worker_factory_and_mounts(tmp_path, monkeypatch, ctx, model_window, expected_window):
    source = tmp_path / "src"
    source.mkdir()
    monkeypatch.setenv("SCA_ASES_SRC_DIR", str(source))
    settings = Settings(_env_file=None, sandbox_driver="docker", data_dir=tmp_path,
                        agent_backend="ases", ases_mode="qa", ases_window=10_000)
    backend = make_agent_backend(settings)
    assert isinstance(backend, AsesBackend)
    assert backend.name == "ases"
    assert backend.sandbox_image == settings.pi_sandbox_image

    additions = backend.sandbox_additions(ctx)
    source_mount, home_mount = additions.mounts
    assert source_mount.source == str(source.resolve()) and source_mount.read_only
    assert home_mount == Mount(source=ctx.agent_home_host, target=ctx.agent_home)
    assert additions.env == {"HOME": ctx.agent_home}
    backend.state_transport = "sync"
    assert backend.sandbox_additions(ctx).mounts == [source_mount]

    sandbox = ScriptedSandbox('{"type":"turn_completed","final_message":""}')
    ctx = ctx.model_copy(update={"image": "custom", "model": "custom-model",
                                 "model_context_window": model_window})
    await collect(backend, sandbox, ctx)
    _, argv, options = sandbox.calls[0]
    assert argv[argv.index("--pi-bin") + 1] == "/opt/sca-pi/node_modules/.bin/pi"
    assert argv[argv.index("--mode") + 1] == "qa"
    assert argv[argv.index("--model") + 1] == "custom-model"
    assert argv[argv.index("--window") + 1] == expected_window
    assert options["env"]["PYTHONPATH"] == source_mount.target


@pytest.mark.parametrize(("code", "timed_out", "terminal", "match"), [
    (1, False, "error", "upstream failed"),
    (1, False, "turn_completed", "exit code 1"),
    (3, False, "error", "budget"),
    (4, False, "error", "window"),
    (0, False, "error", "upstream failed"),
    (0, True, "turn_completed", "timed out"),
    (0, False, "message", "missing turn_completed"),
    (None, False, "turn_completed", "missing exit status"),
])
async def test_failed_turn(tmp_path, ctx, code, timed_out, terminal, match):
    transcript = json.dumps({"type": terminal, "message": f"upstream failed {KEY}",
                             "text": KEY, "final_message": KEY})
    stderr = f"stderr diagnostic {KEY}"
    sandbox = ScriptedSandbox(transcript, exit_code=code, timed_out=timed_out, stderr=stderr)
    backend = AsesBackend("model", tmp_path)
    events = []
    with pytest.raises(AgentTurnError, match=match) as exc:
        async for event in backend.run_turn(
            sandbox, "sandbox", ctx, "prompt", session_id=None, timeout_s=30,
        ):
            events.append(event)
    assert all(event.type != "turn_completed" for event in events)
    assert KEY not in str(exc.value)
    assert "[REDACTED]" in str(exc.value)


async def test_sandbox_error_is_redacted(tmp_path, ctx):
    class FailingSandbox:
        def exec(self, *args, **kwargs):
            raise SandboxError(f"failed to execute {json.dumps(KEY)}")

    with pytest.raises(AgentTurnError, match="failed to execute") as exc:
        await collect(AsesBackend("model", tmp_path), FailingSandbox(), ctx)
    assert json.dumps(KEY)[1:-1] not in str(exc.value)


@pytest.mark.parametrize("configured", [False, True])
async def test_missing_source_dir(tmp_path, ctx, configured):
    backend = AsesBackend("model", tmp_path / "missing" if configured else None)
    sandbox = ScriptedSandbox("")
    with pytest.raises(AgentTurnError, match="SCA_ASES_SRC_DIR"):
        backend.sandbox_additions(ctx)
    with pytest.raises(AgentTurnError, match="SCA_ASES_SRC_DIR"):
        await collect(backend, sandbox, ctx)
    assert not sandbox.calls


async def test_invalid_turn_context(tmp_path, ctx):
    backend = AsesBackend("model", tmp_path)
    sandbox = ScriptedSandbox("")
    with pytest.raises(AgentTurnError, match="model_api_key"):
        await collect(backend, sandbox, ctx.model_copy(update={"model_api_key": None}))
    with pytest.raises(AgentTurnError, match="Invalid ASES session ID"):
        await collect(backend, sandbox, ctx, session_id="../escape")
    assert not sandbox.calls
