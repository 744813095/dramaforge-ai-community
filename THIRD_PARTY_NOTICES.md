# 第三方来源说明

## Alembic 迁移模板

本项目的 `backend/alembic/script.py.mako` 沿用了 Alembic 1.16.5 的通用迁移模板。`backend/alembic/env.py` 也沿用了官方示例中配置日志和运行迁移事务的写法。[迁移模板](https://github.com/sqlalchemy/alembic/blob/c026cf70aece7d6cddf929cb37748c6076b1d528/alembic/templates/generic/script.py.mako) · [迁移环境](https://github.com/sqlalchemy/alembic/blob/c026cf70aece7d6cddf929cb37748c6076b1d528/alembic/templates/generic/env.py)

[上游许可证](https://github.com/sqlalchemy/alembic/blob/c026cf70aece7d6cddf929cb37748c6076b1d528/LICENSE)

```text
Copyright 2009-2025 Michael Bayer.

Permission is hereby granted, free of charge, to any person obtaining a copy of
this software and associated documentation files (the "Software"), to deal in
the Software without restriction, including without limitation the rights to
use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies
of the Software, and to permit persons to whom the Software is furnished to do
so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Element Plus 图标注册示例

`frontend/src/main.ts` 中从 `@element-plus/icons-vue` 导入图标、遍历组件并注册到 Vue 应用的写法见 Element Plus 官方图标文档。[官方示例](https://github.com/element-plus/element-plus/blob/3645a6bc79a8e949f8dfff04da3d643cef1fcf50/docs/en-US/component/icon.md#L44-L52)

[上游许可证](https://github.com/element-plus/element-plus/blob/3645a6bc79a8e949f8dfff04da3d643cef1fcf50/LICENSE)

```text
MIT License

Copyright (c) 2020-PRESENT Element Plus

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## short-drama 编剧提示

DramaForge AI v0.1.0 的 `backend/app/ai/agents/script_writer.py` 使用了 0xsline 的微短剧编剧 Skill 中的一句角色描述。该版本的公开源码仅包含相关提示语，开发时使用的八份参考文档未随 v0.1.0 发布。[编剧 Skill](https://github.com/0xsline/short-drama/blob/8979a428c31a865421d661bdb606e24314b683a0/SKILL.md#L3)

[上游许可证](https://github.com/0xsline/short-drama/blob/8979a428c31a865421d661bdb606e24314b683a0/LICENSE)

```text
MIT License

Copyright (c) 2025 0xsline

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Seedance 2.0 工作流设计参考

漫剧模块的片段续写、失败重试、类型模板和 IP 检查借鉴了 Iamemily2050（@iamemily2050）在 Seedance 2.0 Skill OS 中整理的工作流程。该项目使用 MIT 许可证。[续写流程](https://github.com/Emily2040/seedance-2.0/blob/4668457e560eee06e95d7fcfdf441c8c0bba802e/skills/seedance-sequence/SKILL.md) · [重试流程](https://github.com/Emily2040/seedance-2.0/blob/4668457e560eee06e95d7fcfdf441c8c0bba802e/skills/seedance-troubleshoot/SKILL.md) · [类型模板](https://github.com/Emily2040/seedance-2.0/blob/4668457e560eee06e95d7fcfdf441c8c0bba802e/skills/seedance-recipes/SKILL.md) · [IP 检查](https://github.com/Emily2040/seedance-2.0/blob/4668457e560eee06e95d7fcfdf441c8c0bba802e/skills/seedance-copyright/SKILL.md) · [上游许可证](https://github.com/Emily2040/seedance-2.0/blob/4668457e560eee06e95d7fcfdf441c8c0bba802e/LICENSE)

## InsightFace 可选接口和模型权重

人脸一致性功能可调用单独安装的 InsightFace Python 包。`backend/app/services/local_face_models.py` 通过 `model_zoo.get_model` 加载使用者指定的本地 ONNX 检测与识别模型。上游将 Python 库代码按 MIT 许可证提供。[Python 包许可说明](https://github.com/deepinsight/insightface/blob/c6c3af7bd2d0a0bf4b78c78437357f3521aa5d52/python-package/README.md#L8-L12) · [加载接口](https://github.com/deepinsight/insightface/blob/c6c3af7bd2d0a0bf4b78c78437357f3521aa5d52/python-package/insightface/model_zoo/model_zoo.py#L618)

模型权重有单独的许可条件。本仓库的源码发布包不带权重，该适配器也不会代为下载。InsightFace 官方提供的预训练模型（包括 `buffalo_l`）按上游条款仅供非商业研究，商业用途需另行取得相应授权。自行提供的其他模型适用其各自的授权条件。[官方模型许可及授权联系渠道](https://github.com/deepinsight/insightface/blob/c6c3af7bd2d0a0bf4b78c78437357f3521aa5d52/README.md#L38-L49)
