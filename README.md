# DramaForge AI

DramaForge 是一个在本机运行的短剧和漫剧创作工作台。你可以从一句创意开始写分集剧本、拆分镜头，在时间线上逐镜调整，再把画面、配音和字幕合成为视频。前端使用 Vue 3 和 Vite，后端使用 FastAPI 和 SQLite，视频处理依赖 FFmpeg。

## 快速试玩

从 [v0.1.1 下载页](https://github.com/744813095/dramaforge-ai-community/releases/tag/v0.1.1) 下载 `DramaForge-AI-v0.1.1-Local-Quickstart-Fixed.zip` 并完整解压。通过 Git 克隆本仓库后，也可以直接使用根目录下的同名启动文件。

1. 安装 [Python 3.12](https://www.python.org/downloads/) 和 [Node.js 22 或更新版](https://nodejs.org/en/download)（含 npm）。
2. Windows 双击 `Start-DramaForge.cmd`，macOS 双击 `Start-DramaForge.command`。Linux 在项目根目录运行 `sh Start-DramaForge.command`。
3. 首次启动需要联网安装依赖。后端依赖从官方 PyPI 下载，安装完成后终端会显示本地地址，浏览器会打开试玩页。使用时保留终端窗口，结束时按 Ctrl+C。

**第一步无需 API Key。** 在「Agnes 提示词工坊」选「纯文字生成」，填一个人物、地点和事件，再给两个镜头各写一句动作。点「生成提示词」就能看到可复制的分镜描述。也可以去「项目管理」新建一个项目。

仪表盘首次显示「需配置」属正常状态。要让 AI 写剧本，在「AI 配置」添加并设为默认文本服务。需要自动生成视频片段时，再配置默认视频服务。合成 MP4 时另需 FFmpeg 和 ffprobe。

## 手动启动

准备 Python 3.12、Node.js 22（含 npm）。如需合成视频，请另外安装 FFmpeg 和 ffprobe，并确认两者能在终端中运行。以下命令适用于 macOS 和 Linux，从仓库根目录开始。

在第一个终端启动后端。

```sh
cd backend
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

如果要处理独立生产队列，可以另开一个终端，在同一后端环境运行 `python -m app.worker_main`。

在另一个终端启动前端。

```sh
cd frontend
npm ci
npm run dev -- --host 127.0.0.1
```

在浏览器中打开 [创作工作台](http://127.0.0.1:5173)。后端启动时会初始化本地数据库。[健康检查](http://127.0.0.1:8000/api/health) 返回 `status: ok` 后即可开始。

## 从一个分镜开始

1. 在「项目管理」创建一个测试项目，例如一分钟的雨夜短剧。
2. 要生成剧本，先在「AI 配置」添加你自己的文本服务，在项目里生成分集剧本。图像、视频和语音生成按所选服务另行配置及计费。
3. 打开剧本工作台，生成分镜，检查每个镜头的画面描述、时长和对应台词。准备好画面和音轨后可用 FFmpeg 合成 MP4，并导出字幕。

这套工作台面向可信的本机单人环境。服务配置、项目数据库和生成文件存放在本机。请保管好模型密钥与 `backend/data/` 目录。

仓库提供程序源码与离线测试。运行时自建 SQLite 数据库；模型、示例成片和扩展编剧知识库需自行准备。缺少扩展知识库时，剧本生成仍使用内置提示词，题材指南为空。

## 运行测试

在已激活虚拟环境的 `backend/` 目录运行 `python -m pytest -q`。后端首次启动并初始化数据库后，可以运行 `python -m app.worker_main --check` 检查任务队列是否就绪。

前端测试与构建使用以下命令。

```sh
cd frontend
npm ci
npm test
npm run build
```

## 可选的人脸一致性检查

人脸模型默认关闭。普通项目、分镜编辑和视频导出可以直接使用。InsightFace 官方预训练模型（包括 `buffalo_l`）仅限非商业研究。用于商业制片或服务时，请自备已获得相应用途授权的兼容模型。[InsightFace 官方许可](https://github.com/deepinsight/insightface#license)

若已取得授权，将本地检测模型和特征提取模型分别命名为 `detection.onnx`、`recognition.onnx`，放在同一目录。为后端与独立 worker 设置 `DF_FACE_MODEL_DIR`，值为该目录的绝对路径。安装可选推理依赖后重启进程。更换模型后应重新采集角色锚点。具体依赖见 [后端依赖说明](backend/requirements.txt)。

## 许可证

本项目源码采用 [MIT 许可证](LICENSE)。模板和官方示例的来源、版权声明及许可全文见[第三方说明](THIRD_PARTY_NOTICES.md)。模型、外部服务和单独安装的依赖按各自条款使用。
