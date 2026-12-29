"""Set up and run the local API, frontend, and PostgreSQL on Linux or Windows.

Linux:   python3 scripts/run.py
Windows: py scripts/run.py
"""

import argparse
import hashlib
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
VENV = BACKEND / ".venv"
IS_WINDOWS = os.name == "nt"


def run(command, cwd=ROOT, capture=False):
    shown = " ".join(map(str, command))
    print(f"\n> {shown}", flush=True)
    return subprocess.run(command, cwd=cwd, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None)


def executable(name):
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"Required command not found: {name}")
    return path


def prepare_env():
    env_file = ROOT / ".env"
    if not env_file.exists():
        shutil.copyfile(ROOT / ".env.example", env_file)
        if not IS_WINDOWS:
            env_file.chmod(0o600)
        print("Created .env from .env.example")
    contents = env_file.read_text(encoding="utf-8")
    match = re.search(r"^JWT_SECRET=(.*)$", contents, re.MULTILINE)
    if match and not match.group(1).strip():
        contents = contents[:match.start(1)] + secrets.token_urlsafe(48) + contents[match.end(1):]
        env_file.write_text(contents, encoding="utf-8")
        print("Generated JWT_SECRET in .env")
    elif not match:
        with env_file.open("a", encoding="utf-8") as handle:
            handle.write("\nJWT_SECRET=" + secrets.token_urlsafe(48) + "\n")
        print("Added JWT_SECRET to .env")


def venv_python():
    return VENV / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")


def prepare_python():
    python = venv_python()
    if python.exists():
        if not is_supported_python([str(python)]):
            raise RuntimeError(f"{VENV} requires Python 3.11 or newer. Move it aside and rerun.")
    else:
        candidates = [["py", "-3.11"]] if IS_WINDOWS else [["python3.11"]]
        candidates.append([sys.executable])
        selected = next((command for command in candidates
                         if shutil.which(command[0]) and is_supported_python(command)), None)
        if selected:
            run([*selected, "-m", "venv", str(VENV)])
        elif shutil.which("uv"):
            run(["uv", "venv", "--python", "3.11", "--seed", str(VENV)])
        else:
            raise RuntimeError("Python 3.11 or newer is required. Install it, or install uv so it can fetch Python 3.11.")
    return python


def is_supported_python(command):
    try:
        result = subprocess.run([*command, "-c", "import sys; print(sys.version_info >= (3, 11))"],
                                capture_output=True, text=True, check=True)
        return result.stdout.strip() == "True"
    except (OSError, subprocess.CalledProcessError):
        return False


def install_if_changed(command, source, marker, cwd):
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    if marker.exists() and marker.read_text(encoding="ascii").strip() == digest:
        return
    run(command, cwd=cwd)
    marker.write_text(digest + "\n", encoding="ascii")


def needs_seed(python):
    probe = "from sqlalchemy import inspect; from app.core.db import get_engine; print(inspect(get_engine()).has_table('users'))"
    return run([str(python), "-c", probe], cwd=BACKEND, capture=True).stdout.strip() != "True"


def stop_process(process):
    if process.poll() is not None:
        return
    if IS_WINDOWS:
        # npm starts a child process; taskkill stops the whole tree.
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", action="store_true", help="Run the demo seed again")
    parser.add_argument("--setup-only", action="store_true", help="Set up without starting servers")
    parser.add_argument("--skip-docker", action="store_true", help="Use an already running database")
    args = parser.parse_args()

    prepare_env()
    if not args.skip_docker:
        executable("docker")
        run(["docker", "compose", "up", "-d", "--wait", "db"])

    python = prepare_python()
    install_if_changed([str(python), "-m", "pip", "install", "-r", "requirements.txt"],
                       BACKEND / "requirements.txt", VENV / ".sunpower-requirements.sha256", BACKEND)

    npm = executable("npm")
    node_modules = FRONTEND / "node_modules"
    marker = node_modules / ".sunpower-lock.sha256"
    if not node_modules.exists():
        node_modules.mkdir()
    install_if_changed([npm, "ci"], FRONTEND / "package-lock.json", marker, FRONTEND)

    if args.seed or needs_seed(python):
        run([str(python), "-m", "seed.seed_all"], cwd=BACKEND)
    if args.setup_only:
        print("Setup complete.")
        return

    print("\nAPI: http://localhost:8000/docs | Frontend: http://localhost:5173")
    print("Press Ctrl+C to stop both servers. PostgreSQL stays running.\n", flush=True)
    child_options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WINDOWS else {"start_new_session": True}
    api = subprocess.Popen([str(python), "-m", "uvicorn", "app.main:app", "--reload"],
                           cwd=BACKEND, **child_options)
    try:
        frontend = subprocess.Popen([npm, "run", "dev"], cwd=FRONTEND, **child_options)
    except Exception:
        stop_process(api)
        raise
    try:
        while api.poll() is None and frontend.poll() is None:
            time.sleep(0.5)
        raise RuntimeError("A server exited; check its output above.")
    except KeyboardInterrupt:
        print("\nStopping servers...")
    finally:
        stop_process(frontend)
        stop_process(api)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
