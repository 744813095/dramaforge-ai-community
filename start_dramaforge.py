"""Run DramaForge Community locally with Python 3.12 and Node.js 22+."""
import argparse
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import webbrowser

ROOT = Path(__file__).resolve().parent
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
STATE = ROOT / ".dramaforge"
VENV = STATE / "venv"
PYTHON = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


@contextmanager
def instance_lock():
    # OS locks are released if the launcher exits unexpectedly.
    STATE.mkdir(exist_ok=True)
    with (STATE / "instance.lock").open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("此副本已在安装或运行。请查看已打开的启动窗口。") from exc
        yield


def stamp_matches(name, value):
    path = STATE / name
    return path.is_file() and path.read_text(encoding="utf-8") == value


def set_stamp(name, value):
    temp = STATE / (name + ".tmp")
    temp.write_text(value, encoding="utf-8")
    temp.replace(STATE / name)


def prepare():
    node = shutil.which("node")
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not (node and npm):
        raise RuntimeError("请安装 Node.js 22 或更新版本（含 npm），再重新打开启动器。")
    major = subprocess.check_output([node, "-p", "process.versions.node.split('.')[0]"], text=True).strip()
    if int(major) < 22:
        raise RuntimeError("请升级至 Node.js 22 或更新版本，再重新打开启动器。")

    location = str(VENV)
    if not PYTHON.is_file() or not stamp_matches("venv-ready", location):
        print("首次准备独立 Python 环境…", flush=True)
        (STATE / "backend-ready").unlink(missing_ok=True)
        subprocess.run([sys.executable, "-m", "venv", "--clear", str(VENV)], check=True)
        set_stamp("venv-ready", location)

    req = BACKEND / "requirements.txt"
    py_signature = hashlib.sha256(req.read_bytes()).hexdigest()
    if not stamp_matches("backend-ready", py_signature):
        print("正在从官方 PyPI 安装后端依赖…", flush=True)
        # Keep this install independent of configured pip mirrors.
        pip_env = os.environ.copy()
        pip_env["PIP_CONFIG_FILE"] = os.devnull
        subprocess.run(
            [
                str(PYTHON), "-m", "pip", "--isolated", "install",
                "--index-url", "https://pypi.org/simple", "-r", str(req),
            ],
            env=pip_env,
            check=True,
        )
        set_stamp("backend-ready", py_signature)

    # Each step keeps its own stamp so an interrupted build can be retried.
    manifests = [FRONTEND / name for name in ("package.json", "package-lock.json")]
    digest = hashlib.sha256(major.encode())
    for path in manifests:
        digest.update(path.read_bytes())
    deps_signature = digest.hexdigest()
    if not (FRONTEND / "node_modules" / "vite" / "package.json").is_file() or not stamp_matches("npm-ready", deps_signature):
        print("正在安装前端依赖…", flush=True)
        subprocess.run([npm, "ci", "--include=dev", "--no-fund", "--no-audit"], cwd=FRONTEND, check=True)
        set_stamp("npm-ready", deps_signature)
    for path in [FRONTEND / "index.html", FRONTEND / "vite.config.ts", *sorted((FRONTEND / "src").rglob("*"))]:
        if path.is_file():
            digest.update(path.relative_to(FRONTEND).as_posix().encode())
            digest.update(path.read_bytes())
    if not (FRONTEND / "dist" / "index.html").is_file() or not stamp_matches("build-ready", digest.hexdigest()):
        print("正在构建本地界面…", flush=True)
        subprocess.run([npm, "run", "build"], cwd=FRONTEND, check=True)
        set_stamp("build-ready", digest.hexdigest())


def serve(open_browser):
    # Backend migrations, generated files, and the SQLite database stay in this copy.
    os.chdir(BACKEND)
    sys.path.insert(0, str(BACKEND))
    (BACKEND / "data").mkdir(exist_ok=True)
    os.environ["DF_DATABASE_URL"] = "sqlite+aiosqlite:///" + (BACKEND / "data" / "dramaforge.db").as_posix()
    os.environ["DF_STORAGE_PATH"] = str(BACKEND / "data" / "storage")
    os.environ["DF_MINIMAL"] = "0"

    import uvicorn
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles
    from app.main import app

    dist = FRONTEND / "dist"
    app.mount("/assets", StaticFiles(directory=dist / "assets"), name="frontend-assets")

    async def index():
        return FileResponse(dist / "index.html")

    # The Vue history router handles these URLs. Other paths retain their normal 404.
    for route in ("/", "/feed", "/autopilot", "/ai-video", "/agnes-prompt", "/projects",
                  "/comic", "/quality-review", "/project/{id}", "/workshop/{id}", "/settings"):
        app.add_api_route(route, index, methods=["GET", "HEAD"], include_in_schema=False)

    class LocalServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started:
                print(f"\nDramaForge 已就绪：{url}\n请保持此窗口打开，按 Ctrl+C 停止。", flush=True)
                if open_browser:
                    threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()

    # Bind before startup. The OS chooses a free port, even if another copy runs.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{port}/agnes-prompt"
        server = LocalServer(uvicorn.Config(app, host="127.0.0.1", port=port))
        server.run(sockets=[listener])
        if not server.started:
            raise RuntimeError("启动失败，请查看上方的后端错误信息。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true", help="只打印本地地址")
    parser.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError("请安装 Python 3.12，并使用 Python 3.12 运行启动器。")
    if not (BACKEND / "requirements.txt").is_file() or not (FRONTEND / "package-lock.json").is_file():
        raise RuntimeError("请先解压完整分享包，再从包含 backend 和 frontend 的目录启动。")
    if args.serve:
        with instance_lock():
            serve(not args.no_browser)
    else:
        with instance_lock():
            prepare()
        command = [str(PYTHON), str(Path(__file__).resolve()), "--serve"]
        if args.no_browser:
            command.append("--no-browser")
        if os.name == "nt":
            subprocess.run(command, check=True)
        else:
            os.execv(str(PYTHON), command)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(f"\nDramaForge 启动失败：{exc}", file=sys.stderr)
        sys.exit(1)
