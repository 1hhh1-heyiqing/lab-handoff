# lab-handoff — 课题组「可复现交接包」v0.3.0

解决的事：师兄师姐毕业走了，留下的代码跑不起来、数据找不到、环境配不上；下一届接手靠猜。
扫描仓库，自动找出口/依赖/数据/权重/环境变量/测试，生成交接说明 + Dockerfile + env.example，
可跑多步冒烟验证，最后打成一个 zip 交接包。

**为什么不只是 Docker**：Docker 只锁环境；交接真正丢的是“从哪跑、数据/权重在哪、要哪些 key、跑完什么算成功”，
这些 Docker 给不了。Dockerfile 只是本工具的一个产物。

## 用法（Python 3.9+，无第三方依赖）

```powershell
cd D:\deepseek\lab-handoff
handoff scan   <repo>                       # 生成 <repo>\handoff\{HANDOFF.md, handoff.json, Dockerfile, .dockerignore, env.example}
handoff verify <repo>                       # 自动选冒烟命令（pytest / unittest / npm test）
handoff verify <repo> --cmd "python main.py" --cmd "python -m unittest discover -s tests -q"   # 多步：按序执行，失败即停
handoff bundle <repo>                       # 打包 <repo>\handoff-<name>.zip（含 verify.log / env.example / filelist.tsv）
```

选项：`-o <outdir>` 改输出目录；`verify --timeout 120`；`bundle --zip <path>`。

## v0.3 新增

- **`checksums.sha256`**：对权重文件（.pt/.ckpt/.safetensors…）和 data 目录里的数据文件算 SHA-256（最多 200 个，单文件 ≤200MB），下一届拿到文件可以 `sha256sum -c checksums.sha256` 校验
- **外部来源链接**：从 README/文档里提取 huggingface、hf.co、百度网盘、Google Drive、Kaggle、Zenodo、ModelScope、GitHub 链接，提示可能的数据/模型来源
- **疑似硬编码密钥告警**：扫源码里 `API_KEY = "…"`、`password=…`、`sk-…`、`ghp_…`、`AKIA…` 之类的模式，只报 `文件:行号` 不打印明文

## v0.2 新增

- **`env.example`**：按代码里引用的环境变量和 `.env` 的键生成占位模板（值留空，不复制任何真实密钥）
- **多步验证**：`--cmd` 可重复，逐步记录 rc/耗时/输出，第一步失败就停，结果写进 `handoff.json` 的 `verify.steps`
- **Jupyter 感知**：列出仓库里的 `.ipynb` 并给出 `jupyter nbconvert --to notebook --execute` 提示
- **不扫自己的输出**：包含 `handoff.json` 的目录自动跳过，避免把交接包算进项目文件
- **pytest 缺失时自动退到 unittest**

## 产物

| 文件 | 内容 |
|---|---|
| `HANDOFF.md` | 中文交接说明：怎么跑、依赖、数据与权重、环境变量/密钥、风险清单、验收清单 |
| `handoff.json` | 机器可读版（git 信息、大文件、docker 标记、verify 结果与步骤） |
| `Dockerfile` / `.dockerignore` | 按启发式生成的环境起点（**未实际 build 验证**） |
| `env.example` | 环境变量占位模板 |
| `verify.log` | 每步冒烟命令、返回码、耗时、输出尾部 |
| `filelist.tsv`（zip 内） | 文件清单与大小 |

## 状态

- 已实测：`example-lab`（`python handoff.py scan/verify/bundle`，两步 verify PASS）；`pelican-test`（无测试 → 正确报 UNVERIFIED）
- 仍是启发式 + 一条（或几条）冒烟命令，不保证 Dockerfile 能 build；需要原主人补全确认。
- 下一步：模型权重外部来源清单、`.env` 安全扫描、真实课题组仓库试跑。
