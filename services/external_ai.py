"""External AI engines for all supported board games.

The application owns rules validation. These adapters only ask established
engines for a candidate move and never substitute a handcrafted AI fallback.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import logging
from collections import deque
from queue import Empty, Queue
from pathlib import Path


class AIEngineError(RuntimeError):
    pass


DIFFICULTIES = {
    "easy": {"label": "简单", "move_time_ms": 250, "depth": 5},
    "normal": {"label": "普通", "move_time_ms": 1000, "depth": 10},
    "hard": {"label": "困难", "move_time_ms": 3000, "depth": 16},
}
ENGINE_ENV = {"gomoku": "RAPFI_PATH", "go": "KATAGO_PATH", "xiangqi": "PIKAFISH_PATH", "chess": "STOCKFISH_PATH"}
PROJECT_ROOT = Path(__file__).resolve().parents[1]
logger = logging.getLogger(__name__)
_ENGINE_HEALTH_TTL_SECONDS = 30
_ENGINE_PROBE_TIMEOUT_SECONDS = 10
_engine_health_cache: dict[str, tuple[float, str, bool]] = {}
_AI_CONCURRENCY = threading.BoundedSemaphore(1)


def _engine_env() -> dict[str, str]:
    """Use a private C++ runtime for engines on older Linux hosts, when present."""
    env = os.environ.copy()
    if os.name != "nt":
        library_dir = os.getenv("ENGINE_LIBRARY_PATH", "/opt/gomokubattle-runtime/lib")
        if Path(library_dir, "libstdc++.so.6").is_file():
            env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, (library_dir, env.get("LD_LIBRARY_PATH"))))
    return env


def _is_windows_runtime() -> bool:
    """Return the platform of the Python process, not the host OS of WSL."""
    return os.name == "nt"


def _is_current_platform_binary(path: Path) -> bool:
    """Avoid launching a Windows PE executable from a Linux/WSL service."""
    return path.suffix.lower() == ".exe" if _is_windows_runtime() else path.suffix.lower() != ".exe"


def _is_executable(path: Path) -> bool:
    return path.is_file() and _is_current_platform_binary(path) and (_is_windows_runtime() or os.access(path, os.X_OK))


def _engine_starts(game_code: str, path: str) -> bool:
    """Verify that a configured engine can start on this host.

    A path can be executable while still failing its dynamic linker because of
    missing shared-library versions. Cache probes briefly because the catalog
    endpoint is requested whenever a board page opens.
    """
    cached = _engine_health_cache.get(game_code)
    now = time.monotonic()
    if cached and cached[1] == path and now - cached[0] < _ENGINE_HEALTH_TTL_SECONDS:
        return cached[2]
    try:
        if game_code in {"chess", "xiangqi"}:
            probe = subprocess.run([path], input="uci\nquit\n", text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=_ENGINE_PROBE_TIMEOUT_SECONDS, cwd=str(Path(path).parent), env=_engine_env())
            healthy = probe.returncode == 0 and "uciok" in probe.stdout
        elif game_code == "go":
            probe = subprocess.run([path, "version"], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=_ENGINE_PROBE_TIMEOUT_SECONDS, cwd=str(Path(path).parent), env=_engine_env())
            healthy = probe.returncode == 0
        else:
            probe = subprocess.run([path], input="START 15\nEND\n", text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=_ENGINE_PROBE_TIMEOUT_SECONDS, cwd=str(Path(path).parent), env=_engine_env())
            healthy = probe.returncode == 0 and "OK" in probe.stdout
    except (OSError, subprocess.SubprocessError):
        healthy = False
    _engine_health_cache[game_code] = (now, path, healthy)
    return healthy


def difficulty_profile(value: str) -> dict:
    try:
        return DIFFICULTIES[value]
    except KeyError as exc:
        raise AIEngineError("不支持的 AI 难度") from exc


def resolve_path(game_code: str) -> str | None:
    variable = ENGINE_ENV[game_code]
    configured = os.getenv(variable)
    if configured:
        path = Path(configured).expanduser()
        if _is_executable(path):
            return str(path)
    names = {
        "gomoku": ("rapfi.exe",) if _is_windows_runtime() else ("rapfi",),
        "go": ("katago.exe",) if _is_windows_runtime() else ("katago",),
        "xiangqi": ("pikafish.exe",) if _is_windows_runtime() else ("pikafish",),
        "chess": ("stockfish.exe",) if _is_windows_runtime() else ("stockfish",),
    }
    found = next((shutil.which(name) for name in names[game_code] if shutil.which(name)), None)
    if found:
        return found
    katago_candidates = [
        PROJECT_ROOT / "engines/katago-v1.15.3-eigen-windows-x64/katago.exe"
    ] if _is_windows_runtime() else [
        PROJECT_ROOT / "engines/katago-v1.15.3-eigen-linux-x64/katago"
    ]
    local_candidates = {
        "gomoku": [PROJECT_ROOT / "engines/Rapfi-engine/pbrain-rapfi-linux-clang-avx2", PROJECT_ROOT / "engines/Rapfi-engine/pbrain-rapfi-windows-avx2.exe"],
        "go": katago_candidates,
        "xiangqi": [PROJECT_ROOT / "engines/Pikafish.2026-01-02/Linux/pikafish-avx2", PROJECT_ROOT / "engines/Pikafish.2026-01-02/Windows/pikafish-avx2.exe"],
        "chess": [PROJECT_ROOT / "engines/stockfish-ubuntu-x86-64-avx2/stockfish/stockfish-ubuntu-x86-64-avx2", PROJECT_ROOT / "engines/stockfish-windows-x86-64-avx2/stockfish/stockfish-windows-x86-64-avx2.exe"],
    }
    for candidate in local_candidates[game_code]:
        if _is_executable(candidate):
            return str(candidate)
    return None


def go_resources() -> tuple[str | None, str | None]:
    config = os.getenv("KATAGO_CONFIG")
    model = os.getenv("KATAGO_MODEL")
    path = resolve_path("go")
    folder = Path(path).parent if path else None
    config_file = folder / "default_gtp.cfg" if folder else None
    config = config or (str(config_file) if config_file and config_file.is_file() else None)
    if not model:
        models = sorted((PROJECT_ROOT / "engines").rglob("*.bin.gz"))
        model = str(models[0]) if models else None
    return config, model


def engine_status() -> dict[str, dict]:
    result = {}
    for code, variable in ENGINE_ENV.items():
        path = resolve_path(code)
        ready = bool(path) and _engine_starts(code, path)
        if code == "go":
            config, model = go_resources()
            ready = ready and bool(config) and bool(model)
        result[code] = {"configured": ready, "path": path, "variable": variable}
    return result


def require_engine(game_code: str) -> None:
    if engine_status()[game_code]["configured"]:
        return
    messages = {
        "gomoku": "Rapfi 未部署，请配置 RAPFI_PATH",
        "go": "KataGo 未部署，请配置 KATAGO_PATH、KATAGO_CONFIG 和 KATAGO_MODEL",
        "xiangqi": "Pikafish 未部署，请配置 PIKAFISH_PATH",
        "chess": "Stockfish 未部署，请配置 STOCKFISH_PATH",
    }
    raise AIEngineError(messages[game_code])


def _run(command: list[str], commands: list[str], timeout: float, cwd: str | None = None, response: callable | None = None) -> str:
    response = response or (lambda line: "bestmove " in line)
    try:
        process_command = command
        # Windows console programs executed from WSL may buffer stdout forever
        # when connected to a pipe. `script` gives them a pseudo-terminal while
        # retaining the same stdin/stdout contract for the adapters.
        if os.name != "nt" and Path(command[0]).suffix.lower() == ".exe":
            launch_dir = cwd or os.getcwd()
            windows_command = [command[0]]
            for argument in command[1:]:
                candidate = Path(argument)
                windows_command.append(os.path.relpath(candidate, launch_dir) if candidate.is_absolute() and candidate.is_file() else argument)
            process_command = ["script", "-qfec", shlex.join(windows_command), "/dev/null"]
        process = subprocess.Popen(process_command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=cwd, env=_engine_env())
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write("\n".join(commands) + "\n")
        process.stdin.flush()
        lines: Queue[str | None] = Queue()

        def read_output():
            for line in process.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=read_output, daemon=True).start()
        output = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = lines.get(timeout=max(0.01, deadline - time.monotonic()))
            except Empty:
                break
            if line is None:
                break
            output.append(line)
            if response(line):
                break
        if process.poll() is None:
            try:
                process.stdin.write("quit\n")
                process.stdin.flush()
            except OSError:
                pass
            process.kill()
        process.wait(timeout=2)
        return "".join(output)
    except (OSError, subprocess.SubprocessError, Empty) as exc:
        raise AIEngineError("AI 引擎启动或思考失败") from exc


class _PersistentGtp:
    """One serialized KataGo GTP process, keeping the neural model in memory."""

    def __init__(self):
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._output: Queue[str | None] = Queue()
        self._output_tail: deque[str] = deque(maxlen=12)
        self._stderr_tail: deque[str] = deque(maxlen=12)
        self._command: tuple[str, ...] | None = None
        self._cwd: str | None = None

    def _stop(self):
        if self._process and self._process.poll() is None:
            self._process.kill()
            self._process.wait(timeout=2)
        self._process = None
        self._command = None
        self._cwd = None
        self._output = Queue()
        self._output_tail.clear()
        self._stderr_tail.clear()

    def _start(self, command: list[str], cwd: str | None):
        process_command = command
        if os.name != "nt" and Path(command[0]).suffix.lower() == ".exe":
            launch_dir = cwd or os.getcwd()
            windows_command = [command[0]]
            for argument in command[1:]:
                candidate = Path(argument)
                windows_command.append(os.path.relpath(candidate, launch_dir) if candidate.is_absolute() and candidate.is_file() else argument)
            process_command = ["script", "-qfec", shlex.join(windows_command), "/dev/null"]
        process = subprocess.Popen(process_command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cwd, env=_engine_env())
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        self._process = process
        self._command, self._cwd = tuple(command), cwd
        output_queue = self._output
        output_tail = self._output_tail
        stderr_tail = self._stderr_tail

        def read_output():
            for line in process.stdout:
                output_tail.append(line.strip())
                output_queue.put(line)
            output_queue.put(None)

        def read_stderr():
            for line in process.stderr:
                stderr_tail.append(line.strip())

        threading.Thread(target=read_output, daemon=True).start()
        threading.Thread(target=read_stderr, daemon=True).start()

    def _exit_error(self) -> AIEngineError:
        code = self._process.poll() if self._process else None
        detail = " ".join(self._stderr_tail or self._output_tail).strip()
        logger.error("KataGo exited unexpectedly (exit code %s): %s", code, detail or "no output")
        return AIEngineError("AI 服务暂时不可用，请稍后重试")

    def request(self, command: list[str], commands: list[str], timeout: float, cwd: str, response: callable) -> str:
        with self._lock:
            for attempt in range(2):
                if self._process is None or self._process.poll() is not None or self._command != tuple(command) or self._cwd != cwd:
                    self._stop()
                    try:
                        self._start(command, cwd)
                    except (OSError, subprocess.SubprocessError) as exc:
                        self._stop()
                        raise AIEngineError("KataGo 引擎启动失败") from exc
                try:
                    assert self._process and self._process.stdin
                    self._process.stdin.write("\n".join(commands) + "\n")
                    self._process.stdin.flush()
                    output, deadline, exited = [], time.monotonic() + timeout, False
                    while time.monotonic() < deadline:
                        try:
                            line = self._output.get(timeout=max(0.01, deadline - time.monotonic()))
                        except Empty:
                            break
                        if line is None:
                            error = self._exit_error()
                            self._stop()
                            if attempt == 0:
                                exited = True
                                break
                            raise error
                        output.append(line)
                        if response(line):
                            return "".join(output)
                    if exited:
                        continue
                    self._stop()
                    raise AIEngineError("KataGo 思考超时")
                except (OSError, subprocess.SubprocessError) as exc:
                    self._stop()
                    raise AIEngineError("KataGo 引擎通信失败") from exc
            raise AIEngineError("KataGo 意外退出")


_KATAGO_GTP = _PersistentGtp()


def warm_go_engine() -> None:
    """Start loading KataGo in the background; failures remain visible on play."""
    path = resolve_path("go")
    config, model = go_resources()
    if not path or not config or not model:
        return
    command = _go_command(path, config, model)
    try:
        with _KATAGO_GTP._lock:
            if _KATAGO_GTP._process is None or _KATAGO_GTP._process.poll() is not None:
                _KATAGO_GTP._stop()
                _KATAGO_GTP._start(command, str(Path(path).parent))
    except (AIEngineError, OSError, subprocess.SubprocessError):
        _KATAGO_GTP._stop()


def _bestmove(output: str) -> str:
    match = re.search(r"^bestmove\s+(\S+)", output, re.MULTILINE)
    if not match or match.group(1) == "(none)":
        raise AIEngineError("AI 引擎没有返回可用着法")
    return match.group(1)


def choose_chess(state: dict, difficulty: str) -> dict:
    path = resolve_path("chess")
    if not path:
        raise AIEngineError("Stockfish 未部署，请配置 STOCKFISH_PATH")
    profile = difficulty_profile(difficulty)
    output = _run([path], ["uci", "setoption name Threads value 1", "setoption name Hash value 16", "isready", "ucinewgame", "isready", f"position fen {state['fen']}", f"go movetime {profile['move_time_ms']}"], profile["move_time_ms"] / 1000 + 5, cwd=str(Path(path).parent))
    return {"uci": _bestmove(output)}


def choose_xiangqi(state: dict, difficulty: str) -> dict:
    from services.pikafish import board_to_fen, _uci_to_move

    path = resolve_path("xiangqi")
    if not path:
        raise AIEngineError("Pikafish 未部署，请配置 PIKAFISH_PATH")
    profile = difficulty_profile(difficulty)
    # Pikafish keeps pikafish.nnue one directory above its CPU-specific binary.
    output = _run([path], ["uci", "setoption name Threads value 1", "setoption name Hash value 16", "isready", "ucinewgame", f"position fen {board_to_fen(state['board'], state['current_player'])}", f"go movetime {profile['move_time_ms']}"], profile["move_time_ms"] / 1000 + 5, cwd=str(Path(path).parent.parent))
    try:
        return _uci_to_move(_bestmove(output))
    except ValueError as exc:
        raise AIEngineError("Pikafish 返回了无效着法") from exc


def _go_coord(row: int, col: int) -> str:
    files = "ABCDEFGHJKLMNOPQRST"
    return f"{files[col]}{19 - row}"


def _go_command(path: str, config: str, model: str) -> list[str]:
    overrides = ["numSearchThreads=1", "numEigenThreadsPerModel=1", "nnCacheSizePowerOfTwo=15"]
    if "human" in Path(model).name.lower():
        overrides.append("humanSLProfile=rank_9d")
    return [path, "gtp", "-config", config, "-model", model, "-override-config", ",".join(overrides)]


def choose_go(state: dict, difficulty: str) -> dict:
    path = resolve_path("go")
    config, model = go_resources()
    if not path or not config or not model:
        raise AIEngineError("KataGo 未部署，请配置 KATAGO_PATH、KATAGO_CONFIG 和 KATAGO_MODEL")
    profile = difficulty_profile(difficulty)
    command_id = 0
    def gtp(command: str) -> str:
        nonlocal command_id
        command_id += 1
        return f"{command_id} {command}"

    commands = [gtp("boardsize 19"), gtp("clear_board"), gtp(f"time_settings 0 {max(1, profile['move_time_ms'] // 1000)} 1")]
    for move in state.get("history", []):
        if not move.get("pass"):
            commands.append(gtp(f"play {'B' if move['player'] == 'black' else 'W'} {_go_coord(move['row'], move['col'])}"))
    commands.append(gtp(f"genmove {'B' if state['current_player'] == 'black' else 'W'}"))
    final_id = command_id
    response_pattern = re.compile(rf"^[=?]\s*{final_id}(?:\s|$)")
    command = _go_command(path, config, model)
    # KataGo model initialization is costly. Keep one serialized GTP process
    # alive so normal moves do not reload the model every turn.
    output = _KATAGO_GTP.request(command, commands, max(30, profile["move_time_ms"] / 1000 + 10), str(Path(path).parent), response=lambda line: bool(response_pattern.match(line)))
    if re.search(rf"^\?\s*{final_id}(?:\s|$)", output, re.MULTILINE):
        logger.error("KataGo rejected a move history: %s", output[-500:])
        raise AIEngineError("KataGo 无法解析当前局面")
    match = re.search(rf"^=\s*{final_id}\s+([^\s]+)", output, re.MULTILINE)
    if not match:
        raise AIEngineError("KataGo 没有返回可用着法")
    if match.group(1).lower() == "pass":
        return {"pass": True}
    square = match.group(1).upper()
    files = "ABCDEFGHJKLMNOPQRST"
    try:
        return {"row": 19 - int(square[1:]), "col": files.index(square[0])}
    except (ValueError, IndexError) as exc:
        raise AIEngineError("KataGo 返回了无效着法") from exc


def choose_gomoku(state: dict, difficulty: str) -> dict:
    path = resolve_path("gomoku")
    if not path:
        raise AIEngineError("Rapfi 未部署，请配置 RAPFI_PATH")
    profile = difficulty_profile(difficulty)
    commands = ["START 15", f"INFO timeout_turn {profile['move_time_ms']}", "BOARD"]
    for row, values in enumerate(state["board"]):
        for col, stone in enumerate(values):
            if stone:
                commands.append(f"{col},{row},{stone}")
    commands.append("DONE")
    output = _run([path], commands, profile["move_time_ms"] / 1000 + 8, cwd=str(Path(path).parent), response=lambda line: bool(re.match(r"^\s*\d+\s*,\s*\d+\s*$", line)))
    match = re.search(r"^(\d+)\s*,\s*(\d+)\s*$", output, re.MULTILINE)
    if not match:
        raise AIEngineError("Rapfi 没有返回可用着法")
    row, col = int(match.group(2)), int(match.group(1))
    if not (0 <= row < 15 and 0 <= col < 15) or state["board"][row][col] != 0:
        raise AIEngineError("Rapfi 返回了非法着法")
    return {"row": row, "col": col}


def choose_move(game_code: str, state: dict, difficulty: str) -> dict:
    selectors = {"gomoku": choose_gomoku, "go": choose_go, "xiangqi": choose_xiangqi, "chess": choose_chess}
    try:
        acquired = _AI_CONCURRENCY.acquire(timeout=5)
        if not acquired:
            raise AIEngineError("AI 引擎当前繁忙，请稍后重试")
        try:
            return selectors[game_code](state, difficulty)
        finally:
            _AI_CONCURRENCY.release()
    except KeyError as exc:
        raise AIEngineError("不支持的 AI 棋种") from exc
