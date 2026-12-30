#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""lab-handoff — 课题组「可复现交接包」MVP.

扫描一个代码仓库，找出口/依赖/数据/权重/环境变量/测试，生成交接文档与 Dockerfile，
再跑一次冒烟验证并把结果记进交接包。

用法:
  python handoff.py scan   <repo> [-o <outdir>]
  python handoff.py verify <repo> [-o <outdir>] [--cmd "<smoke command>"] [--timeout 120]
  python handoff.py bundle <repo> [-o <outdir>] [--zip <path>]
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path

VERSION = "0.3.0"

SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env", "__pycache__",
    ".idea", ".vscode", "dist", "build", ".next", ".nuxt", "target", ".tox",
    ".mypy_cache", ".pytest_cache", ".ipynb_checkpoints",
}
TEXT_EXT = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".java", ".sh", ".ps1",
    ".yml", ".yaml", ".toml", ".cfg", ".ini", ".env", ".txt",
}
WEIGHT_EXT = {".pt", ".pth", ".ckpt", ".bin", ".safetensors", ".onnx", ".h5", ".tflite", ".pb", ".pkl", ".pth.tar"}
DATA_EXT = {".csv", ".tsv", ".jsonl", ".parquet", ".npy", ".npz", ".hdf5", ".db", ".sqlite"}
MEDIA_EXT = {".jpg", ".jpeg", ".png", ".gif", ".mp4", ".mov", ".mkv", ".mp3", ".wav", ".flac", ".webp"}
LARGE_BYTES = 5 * 1024 * 1024
MAX_SCAN_BYTES = 512 * 1024

ENV_PATTERNS = [
    re.compile(r"""os\.environ(?:\.get)?\s*\(\s*["']([A-Z][A-Z0-9_]{2,})["']"""),
    re.compile(r"""os\.getenv\s*\(\s*["']([A-Z][A-Z0-9_]{2,})["']"""),
    re.compile(r"""os\.environ\[\s*["']([A-Z][A-Z0-9_]{2,})["']\s*\]"""),
    re.compile(r"""process\.env\.([A-Z][A-Z0-9_]{2,})"""),
    re.compile(r"""process\.env\[\s*["']([A-Z][A-Z0-9_]{2,})["']\s*\]"""),
]
BENIGN_ENV = {"PATH", "HOME", "USER", "SHELL", "LANG", "TERM", "PWD", "TMPDIR", "TEMP", "TMP",
              "PYTHONPATH", "NODE_ENV", "PORT", "HOST", "DEBUG", "CI"}


def run(cmd, cwd=None, timeout=60):
    """Run argv list; return (rc, stdout, stderr)."""
    try:
        p = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
                           timeout=timeout, encoding="utf-8", errors="replace")
        return p.returncode, (p.stdout or ""), (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except FileNotFoundError as e:
        return 127, "", str(e)


def run_shell(cmd, cwd=None, timeout=60):
    try:
        p = subprocess.run(cmd, cwd=str(cwd) if cwd else None, shell=True, capture_output=True,
                           text=True, timeout=timeout, encoding="utf-8", errors="replace")
        return p.returncode, (p.stdout or ""), (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"


def git_info(repo: Path):
    rc, out, _ = run(["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"], timeout=20)
    if rc != 0 or out.strip() != "true":
        return {"is_git": False}
    info = {"is_git": True}
    for key, args in (
        ("branch", ["rev-parse", "--abbrev-ref", "HEAD"]),
        ("commit", ["log", "-1", "--format=%h %s"]),
    ):
        rc2, out2, _ = run(["git", "-C", str(repo)] + args, timeout=20)
        info[key] = out2.strip() if rc2 == 0 else ""
    rc2, out2, _ = run(["git", "-C", str(repo), "remote", "-v"], timeout=20)
    remotes = []
    for line in out2.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            url = re.sub(r"//[^/@]+@", "//***@", parts[1])  # strip credentials if embedded
            remotes.append(f"{parts[0]} {url} ({parts[-1]})")
    info["remotes"] = sorted(set(remotes))
    rc2, out2, _ = run(["git", "-C", str(repo), "status", "--porcelain"], timeout=20)
    info["dirty_files"] = sum(1 for l in out2.splitlines() if l.strip()) if rc2 == 0 else None
    rc2, out2, _ = run(["git", "-C", str(repo), "ls-files", "-z"], timeout=30)
    info["tracked"] = out2.split("\0") if rc2 == 0 else []
    return info


def walk_files(repo: Path):
    files = []
    dirs = []
    for root, dnames, fnames in os.walk(repo):
        dnames[:] = [d for d in dnames if d not in SKIP_DIRS and not os.path.isfile(os.path.join(root, d, "handoff.json"))]
        for d in dnames:
            dirs.append(Path(root) / d)
        for f in fnames:
            p = Path(root) / f
            try:
                files.append((p, p.stat().st_size))
            except OSError:
                pass
    return files, dirs


def dir_size(d: Path):
    total = 0
    count = 0
    for root, dnames, fnames in os.walk(d):
        dnames[:] = [x for x in dnames if x not in SKIP_DIRS]
        for f in fnames:
            try:
                total += (Path(root) / f).stat().st_size
                count += 1
            except OSError:
                pass
    return count, total


def analyze(repo: Path):
    info = {"tool": "lab-handoff", "version": VERSION, "scanned_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "repo": str(repo)}
    git = git_info(repo)
    info["git"] = {k: v for k, v in git.items() if k != "tracked"}
    tracked = set(git.get("tracked", []))

    files, _ = walk_files(repo)
    info["file_count"] = len(files)
    ext_bytes = {}
    big_files = []
    for p, size in files:
        ext = p.suffix.lower()
        ext_bytes[ext] = ext_bytes.get(ext, 0) + size
        if size >= LARGE_BYTES:
            rel = p.relative_to(repo).as_posix()
            big_files.append({"path": rel, "size_mb": round(size / 1048576, 1),
                              "tracked": rel in tracked})
    info["big_files"] = sorted(big_files, key=lambda x: -x["size_mb"])[:50]
    info["big_files_total"] = len(big_files)

    weights = []
    for p, size in files:
        if p.suffix.lower() in WEIGHT_EXT:
            weights.append({"path": p.relative_to(repo).as_posix(), "size_mb": round(size / 1048576, 2),
                            "tracked": p.relative_to(repo).as_posix() in tracked})
    info["weights"] = sorted(weights, key=lambda x: -x["size_mb"])[:50]
    info["weights_count"] = len(weights)

    data_dirs = {}
    for name in ("data", "datasets", "dataset", "weights", "checkpoints", "models", "assets", "frames",
                 "stills", "outputs", "results", "uploads"):
        d = repo / name
        if d.is_dir():
            n, b = dir_size(d)
            data_dirs[name] = {"files": n, "size_mb": round(b / 1048576, 1)}
    info["data_dirs"] = data_dirs

    # ---- checksums for weights / data files ----
    info["checksums"] = []
    for p, size in files:
        rel = p.relative_to(repo).as_posix()
        top = rel.split("/")[0]
        if p.suffix.lower() in WEIGHT_EXT or (top in data_dirs and size <= 200 * 1024 * 1024):
            try:
                h = hashlib.sha256()
                with open(p, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        h.update(chunk)
                info["checksums"].append({"path": rel, "sha256": h.hexdigest()})
            except OSError:
                pass
            if len(info["checksums"]) >= 200:
                break

    # ---- external links that might point to datasets / weights ----
    refs = set()
    for p, size in files:
        if p.suffix.lower() in (".md", ".txt", ".yml", ".yaml") and size <= MAX_SCAN_BYTES:
            try:
                t = p.read_text("utf-8", errors="ignore")
            except OSError:
                continue
            for m in re.finditer(r"https?://[^\s\)\]\"'>]+", t):
                u = m.group(0).rstrip(".,;`")
                if re.search(r"huggingface|hf\.co|pan\.baidu|drive\.google|kaggle|zenodo|modelscope|github\.com", u):
                    refs.add(u)
    info["external_refs"] = sorted(refs)[:30]

    # ---- hard-coded secret heuristics ----
    secret_hits = []
    pat_assign = re.compile(r"""(?i)\b(api[_-]?key|secret|token|passwd|password|pwd)[\"']?\s*[:=]\s*[\"']([A-Za-z0-9_\-\.]{12,})[\"']""")
    pat_token = re.compile(r"""\b(sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b""")
    for p, size in files:
        if p.suffix.lower() in TEXT_EXT and size <= MAX_SCAN_BYTES:
            try:
                t = p.read_text("utf-8", errors="ignore")
            except OSError:
                continue
            for i, line in enumerate(t.splitlines(), 1):
                if pat_assign.search(line) or pat_token.search(line):
                    secret_hits.append(f"{p.relative_to(repo).as_posix()}:{i}")
    info["secret_warnings"] = secret_hits[:30]

    env_vars = set()
    for p, size in files:
        if size > MAX_SCAN_BYTES or p.suffix.lower() not in TEXT_EXT:
            continue
        try:
            text = p.read_text("utf-8", errors="ignore")
        except OSError:
            continue
        for pat in ENV_PATTERNS:
            for m in pat.finditer(text):
                env_vars.add(m.group(1))
    info["env_vars"] = sorted(v for v in env_vars if v not in BENIGN_ENV)
    env_file = repo / ".env"
    info["has_dotenv"] = env_file.is_file()
    env_names = []
    if env_file.is_file():
        try:
            for line in env_file.read_text("utf-8", errors="ignore").splitlines():
                m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
                if m:
                    env_names.append(m.group(1))
        except OSError:
            pass
    info["dotenv_keys"] = env_names

    # ---- stack detection ----
    py_files = [p for p, _ in files if p.suffix.lower() == ".py"]
    req = repo / "requirements.txt"
    has_req = req.is_file()
    info["requirements"] = []
    if has_req:
        try:
            info["requirements"] = [l.strip() for l in req.read_text("utf-8", errors="ignore").splitlines()
                                    if l.strip() and not l.strip().startswith("#")]
        except OSError:
            pass
    has_pyproject = (repo / "pyproject.toml").is_file()
    has_setup = (repo / "setup.py").is_file()
    pkg = None
    pkg_path = repo / "package.json"
    if pkg_path.is_file():
        try:
            pkg = json.loads(pkg_path.read_text("utf-8", errors="ignore"))
        except Exception:
            pkg = None
    info["node_package"] = {"name": pkg.get("name"), "scripts": list((pkg.get("scripts") or {}).keys()),
                             "main": pkg.get("main")} if isinstance(pkg, dict) else None

    stack = []
    if py_files or has_req or has_pyproject or has_setup:
        stack.append("python")
    if pkg is not None:
        stack.append("node")
    info["stack"] = stack

    py_candidates = ["main.py", "app.py", "run.py", "train.py", "infer.py", "eval.py", "demo.py",
                     "cli.py", "manage.py", "server.py"]
    info["python_entries"] = [c for c in py_candidates if (repo / c).is_file()]
    node_main = None
    test_cmd = None
    if isinstance(pkg, dict):
        scripts = pkg.get("scripts") or {}
        node_main = pkg.get("main") if isinstance(pkg.get("main"), str) else None
        test_script = scripts.get("test") if isinstance(scripts, dict) else None
        if isinstance(test_script, str) and test_script.strip() and "no test specified" not in test_script.lower():
            test_cmd = "npm test"
        if not node_main and (repo / "index.js").is_file():
            node_main = "index.js"
    info["node_main"] = node_main

    tests_present = False
    for p, _ in files:
        rel = p.relative_to(repo).as_posix()
        if p.suffix.lower() == ".py" and (p.name.startswith("test_") or p.name.endswith("_test.py") or "/tests/" in f"/{rel}"):
            tests_present = True
            break
    info["tests_present"] = tests_present
    info["pytest_hint"] = "python -m pytest -q" if (tests_present and "python" in stack) else None
    info["level1_test"] = test_cmd
    info["notebooks"] = [p.relative_to(repo).as_posix() for p, _ in files if p.suffix.lower() == ".ipynb"][:30]

    # ---- suggested commands ----
    install = []
    if has_req:
        install.append("pip install -r requirements.txt")
    elif has_pyproject:
        install.append("pip install -e .")
    if isinstance(pkg, dict):
        install.append("npm ci" if (repo / "package-lock.json").is_file() else "npm install")
    info["install_cmds"] = install

    smoke = []
    if info.get("pytest_hint"):
        smoke.append(info["pytest_hint"])
    if test_cmd:
        smoke.append(test_cmd)
    for e in info["python_entries"]:
        smoke.append(f"python {e} --help")
    if node_main:
        smoke.append(f"node {node_main}")
    info["smoke_candidates"] = smoke

    # ---- Dockerfile ----
    docker = None
    ignore = ".git\nnode_modules\n.venv\nvenv\n__pycache__\n.env\n"
    if stack == ["python"] or ("python" in stack and "node" not in stack):
        entry = info["python_entries"][0] if info["python_entries"] else ""
        lines = ["# Generated by lab-handoff - review before use.",
                 "FROM python:3.12-slim", "WORKDIR /app"]
        if has_req:
            lines += ["COPY requirements.txt ./", "RUN pip install --no-cache-dir -r requirements.txt"]
        elif has_pyproject or has_setup:
            lines += ["COPY . .", "RUN pip install --no-cache-dir ."]
        else:
            lines += ["COPY . ."]
        if not (has_req or has_pyproject or has_setup):
            lines += ["# TODO: declare dependencies (requirements.txt / pyproject.toml)"]
        if not (has_pyproject or has_setup):
            lines += ["COPY . ."]
        if entry:
            lines += [f'CMD ["python", "{entry}"]']
        else:
            lines += ['# TODO: set the real entry point (no main.py/app.py/run.py found)']
        docker = "\n".join(lines) + "\n"
    elif "node" in stack:
        lines = ["# Generated by lab-handoff - review before use.", "FROM node:24-slim", "WORKDIR /app",
                 "COPY package*.json ./", "RUN npm ci || npm install", "COPY . ."]
        if node_main:
            lines += [f'CMD ["node", "{node_main}"]']
        elif isinstance(pkg, dict) and (pkg.get("scripts") or {}).get("start"):
            lines += ['CMD ["npm", "start"]']
        else:
            lines += ["# TODO: set the real entry point"]
        docker = "\n".join(lines) + "\n"
    else:
        docker = ("# Generated by lab-handoff - review before use.\nFROM ubuntu:24.04\nWORKDIR /app\n"
                  "COPY . .\n# TODO: install runtime and set entry point\n")
    info["dockerfile_generated"] = True
    return info, docker, ignore


def render_markdown(info):
    g = info.get("git", {})
    L = []
    A = L.append
    A(f"# {info['repo'].split(chr(92))[-1].split('/')[-1]} · 交接说明（自动生成）")
    A("")
    A(f"生成时间: {info['scanned_at']} · 工具: lab-handoff {VERSION}")
    A("")
    A("## 一眼看懂")
    A(f"- 技术栈: {', '.join(info['stack']) or '未识别'}")
    if g.get("is_git"):
        A(f"- 分支 / 提交: `{g.get('branch', '?')}` @ `{g.get('commit', '?')}`  (未提交改动 {g.get('dirty_files', '?')} 个文件)")
        if g.get("remotes"):
            A(f"- 远端: {'; '.join(g['remotes'][:3])}")
    else:
        A("- 不在 Git 仓库里（建议先 git init 再交接）")
    A(f"- 文件总数（去依赖目录后）: {info['file_count']}，大文件(≥5MB): {info['big_files_total']}")
    if info.get("weights_count"):
        A(f"- 权重/模型文件: {info['weights_count']} 个")
    A("")
    A("## 怎么跑起来")
    A("> 以下命令是工具按文件名猜的，**必须由原主人确认**。")
    if info["install_cmds"]:
        A("1. 装依赖:")
        for c in info["install_cmds"]:
            A(f"   ```\n   {c}\n   ```")
    else:
        A("1. 没找到 requirements.txt / pyproject.toml / package.json，依赖情况未知。")
    A("2. 入口候选:  " + (", ".join(f"`{e}`" for e in info["python_entries"]) if info["python_entries"] else (f"`{info['node_main']}`" if info.get("node_main") else "未发现")))
    A("3. 冒烟测试候选:")
    for c in info["smoke_candidates"][:6]:
        A(f"   - `{c}`")
    if not info["smoke_candidates"]:
        A("   - （未发现，请手动指定：`handoff.py verify <repo> --cmd \"<命令>\"`）")
    if info.get("notebooks"):
        A("   - Jupyter notebooks: " + ", ".join(f"`{n}`" for n in info["notebooks"][:5]) + "（可用 `jupyter nbconvert --to notebook --execute <nb>` 试跑）")
    v = info.get("verify")
    if v:
        A(f"4. 冒烟验证结果: **{v.get('status')}**  (命令 `{v.get('cmd')}`, rc={v.get('rc')}, {v.get('duration_s')}s, {v.get('at')})")
        if v.get("steps"):
            A(f"   共 {len(v['steps'])} 个步骤")
        if v.get("status") != "UNVERIFIED":
            A("   详见 `verify.log`")
    else:
        A("4. 冒烟验证: __尚未运行__ —— 运行 `handoff.py verify <repo>`")
    A("")
    A("## 环境")
    A("- Dockerfile 已生成（**只是起点**，生成于猜测，未实际 build 验证）。")
    A("- 数据/权重通常不进 Git，也常不见于 Dockerfile —— 见下节。")
    A("")
    A("## 数据与权重（交接前必须确认由谁提供）")
    if info.get("data_dirs"):
        for n, v2 in info["data_dirs"].items():
            A(f"- `{n}/`: {v2['files']} 个文件，{v2['size_mb']} MB")
    else:
        A("- 未发现 data/datasets/weights/checkpoints/models 等目录")
    if info.get("weights"):
        A("- 权重文件:")
        for w in info["weights"][:10]:
            A(f"  - `{w['path']}` {w['size_mb']} MB {'(已入库)' if w['tracked'] else '(未入库 - 交接时容易漏!)'}")
    if info.get("big_files"):
        A("- 仓库内大文件（≥5MB，最多列 10 个）:")
        for b in info["big_files"][:10]:
            A(f"  - `{b['path']}` {b['size_mb']} MB")
    if info.get("external_refs"):
        A("- 文档里出现的外部链接（可能是数据/模型来源）:")
        for u in info["external_refs"][:10]:
            A(f"  - {u}")
    if info.get("checksums"):
        A(f"- 已生成 `checksums.sha256`（{len(info['checksums'])} 个权重/数据文件的 SHA-256）")
    A("")
    A("## 环境变量 / 密钥")
    if info.get("env_vars"):
        A("- 代码里引用到的环境变量: " + ", ".join(f"`{v}`" for v in info["env_vars"]))
    else:
        A("- 未在源码里发现明显的环境变量引用")
    if info.get("has_dotenv"):
        A(f"- ⚠️ 发现 `.env`（键: {', '.join(info['dotenv_keys'][:10]) or '无法解析'}）。**不要直接交给下一届**；请提供 `.env.example`。")
    if info.get("secret_warnings"):
        A("- ⚠️ 疑似硬编码密钥/口令: " + ", ".join(f"`{s}`" for s in info["secret_warnings"][:10]) + "（交接前请移除）")
    A("")
    A("## 已知风险 / 待人工确认")
    risks = []
    if not info["tests_present"] and not info.get("level1_test"):
        risks.append("未发现自动化测试：无法自动判断“跑通了”，需要主人给出验证命令。")
    if info.get("weights") and any(not w["tracked"] for w in info["weights"]):
        risks.append("存在未纳入 Git 的权重文件：下一届克隆后不会自动拿到，需提供网盘/模型地址或 LFS。")
    if info["env_vars"]:
        risks.append("依赖环境变量：确保交接时有对应的说明或密钥配置方式。")
    if not info["python_entries"] and not info.get("node_main"):
        risks.append("未找到明显的入口文件（main.py/app.py 等），接手人不知从哪启动。")
    for r in risks:
        A(f"- {r}")
    if not risks:
        A("- 未发现明显风险项")
    A("")
    A("## 交接验收清单（给接手人）")
    A("- [ ] 能按上面的命令装完依赖")
    A("- [ ] `handoff.py verify <repo>` 重新跑，结果为 PASS")
    A("- [ ] 数据和权重已拿到并能读到")
    A("- [ ] 需要的环境变量/密钥已配置（未把密钥写进仓库）")
    A("- [ ] 能复现出原主人说的核心结果")
    A("")
    A("_本文件由 lab-handoff MVP 自动生成，仅供参考，请原主人补全后交接。_")
    return "\n".join(L) + "\n"


def cmd_scan(args):
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        sys.exit(f"repo not found: {repo}")
    out = Path(args.out).resolve() if args.out else repo / "handoff"
    out.mkdir(parents=True, exist_ok=True)
    info, docker, ignore = analyze(repo)
    (out / "handoff.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), "utf-8")
    (out / "HANDOFF.md").write_text(render_markdown(info), "utf-8")
    (out / "Dockerfile").write_text(docker, "utf-8")
    (out / ".dockerignore").write_text(ignore, "utf-8")
    names = sorted(set(info.get("env_vars", [])) | set(info.get("dotenv_keys", [])))
    example = ["# Generated by lab-handoff. Fill in values locally; never commit real secrets."]
    example += [f"{n}=" for n in names]
    (out / "env.example").write_text("\n".join(example) + "\n", "utf-8")
    if info.get("checksums"):
        (out / "checksums.sha256").write_text(
            "\n".join(f"{c['sha256']}  {c['path']}" for c in info["checksums"]) + "\n", "utf-8")
    print(f"[lab-handoff] scanned {repo}")
    print(f"[lab-handoff] stack: {info['stack'] or 'unknown'}; files={info['file_count']}; entries={info['python_entries'] or info.get('node_main')}")
    print(f"[lab-handoff] wrote: {out}\\HANDOFF.md, handoff.json, Dockerfile")
    return 0


def pick_verify_cmd(info, override, repo=None):
    if override:
        return list(override)
    cmd = None
    if info.get("pytest_hint"):
        rc, _, _ = run([sys.executable, "-m", "pytest", "--version"], timeout=20)
        if rc == 0:
            cmd = info["pytest_hint"]
        elif repo is not None and (Path(repo) / "tests").is_dir():
            cmd = 'python -m unittest discover -s tests -p "test*.py" -q'
    if cmd is None and info.get("level1_test"):
        cmd = info["level1_test"]
    return [cmd] if cmd else None


def cmd_verify(args):
    repo = Path(args.repo).resolve()
    out = Path(args.out).resolve() if args.out else repo / "handoff"
    out.mkdir(parents=True, exist_ok=True)
    jf = out / "handoff.json"
    if jf.is_file():
        info = json.loads(jf.read_text("utf-8"))
    else:
        info, docker, ignore = analyze(repo)
        (out / "handoff.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), "utf-8")
    cmds = pick_verify_cmd(info, args.verify_cmd, repo)
    ts = datetime.datetime.now().isoformat(timespec="seconds")
    logf = out / "verify.log"
    if not cmds:
        result = {"status": "UNVERIFIED", "cmd": None, "rc": None, "duration_s": 0, "at": ts,
                  "note": "no test/smoke command detected; pass --cmd"}
    else:
        total0 = time.time()
        log_parts = []
        steps = []
        status = "PASS"
        last_rc = 0
        for i, c in enumerate(cmds, 1):
            t0 = time.time()
            rc, so, se = run_shell(c, cwd=repo, timeout=args.timeout)
            dur = round(time.time() - t0, 2)
            st = "PASS" if rc == 0 else ("TIMEOUT" if rc == 124 else "FAIL")
            steps.append({"n": i, "cmd": c, "status": st, "rc": rc, "duration_s": dur})
            log_parts.append(f"$ [{i}/{len(cmds)}] {c}\n# cwd: {repo}\n# at: {ts}\n# rc={rc} duration={dur}s\n\n{(so + chr(10) + se)[-8000:]}\n")
            last_rc = rc
            if rc != 0:
                status = st
                break
        result = {"status": status, "cmd": " && ".join(s["cmd"] for s in steps), "rc": last_rc,
                  "duration_s": round(time.time() - total0, 2), "at": ts, "steps": steps}
        logf.write_text("\n".join(log_parts), "utf-8")
    info["verify"] = result
    jf.write_text(json.dumps(info, ensure_ascii=False, indent=2), "utf-8")
    (out / "HANDOFF.md").write_text(render_markdown(info), "utf-8")
    print(f"[lab-handoff] verify: {result['status']} cmd={result['cmd']} rc={result['rc']} ({result['duration_s']}s)")
    if result.get("note"):
        print("   " + result["note"])
    return 0 if result["status"] == "PASS" else 1


def cmd_bundle(args):
    repo = Path(args.repo).resolve()
    out = Path(args.out).resolve() if args.out else repo / "handoff"
    if not (out / "handoff.json").is_file():
        sys.exit("先运行 scan（handoff/ 里没有 handoff.json）")
    zp = Path(args.zip).resolve() if args.zip else repo / f"handoff-{repo.name}.zip"
    names = ["HANDOFF.md", "handoff.json", "Dockerfile", ".dockerignore", "verify.log", "env.example", "checksums.sha256"]
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            p = out / n
            if p.is_file():
                z.write(p, n)
        # file inventory
        lines = ["# files (tracked means in git; sizes may be huge)"]
        for p, size in walk_files(repo)[0][:2000]:
            lines.append(f"{p.relative_to(repo).as_posix()}\t{size}")
        z.writestr("filelist.tsv", "\n".join(lines))
    print(f"[lab-handoff] bundle -> {zp}")
    return 0


def main():
    ap = argparse.ArgumentParser(prog="handoff.py", description="课题组可复现交接包 MVP")
    ap.add_argument("--version", action="version", version=f"lab-handoff {VERSION}")
    sub = ap.add_subparsers(dest="subcmd")
    for name in ("scan", "verify", "bundle"):
        p = sub.add_parser(name)
        p.add_argument("repo")
        p.add_argument("-o", "--out", default=None)
        if name == "verify":
            p.add_argument("--cmd", dest="verify_cmd", action="append", default=None,
                           help="冒烟命令，可重复给出多个（按顺序执行，失败即停）")
            p.add_argument("--timeout", type=int, default=120)
        if name == "bundle":
            p.add_argument("--zip", default=None)
    args = ap.parse_args()
    if args.subcmd == "scan":
        return cmd_scan(args)
    if args.subcmd == "verify":
        return cmd_verify(args)
    if args.subcmd == "bundle":
        return cmd_bundle(args)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
