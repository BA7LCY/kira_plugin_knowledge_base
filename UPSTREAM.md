# 来源与移植说明

上游：[AstrBotDevs/AstrBot](https://github.com/AstrBotDevs/AstrBot)，master 提交 4362d7b42cd74a2a91bb8e4ddea541721dc829c2，AGPL-3.0-or-later。保留上游作者权利。初次移植：2026-12-05；2026-12-07 调整了建库模型选择器的 KiraAI 接线，并移除了插件页面中的帮助和源码下载入口；随后将插件设置移入知识库页面，撤下网页问答，保留聊天引用与网页检索。0.1.5 对齐会话级选库及最终返回数，将网页提取密钥改为跨请求轮换，并修正文档详情的分页参数。

2026-12-26 在 4362d7b42 基准上，按范围选择同步了上游 fa267541361ff3be158a051d137e9a47777a4bce 的知识库提交：85a038657、c33459ff5、11e20ae16（分块边界）、2feff51cf（FAISS/BaseVecDB 接口）、0c3b958e9（EPUB 外链）、934d2873a（重排日志脱敏与状态提取）、6bbfd3ac4（清洗严格化）、d34617fc3（BM25 回退匹配过滤）、51946afb9（kb_dense_weight）。未同步备份、Provider 清理、旧入口移除、启动重构、Dashboard 配置链路等提交；上游 2de85680f 的单次围栏扫描此前已在插件实现。清洗严格化保留本插件不记录 Provider 原始异常文本的约束，未照抄上游把 `str(e)` 写入日志或提示的部分。

| 本项目 | 对应上游 |
|---|---|
| engine/knowledge_base | astrbot/core/knowledge_base（含分词停用词、解析、分块及检索融合） |
| engine/db/vec_db | astrbot/core/db/vec_db（FAISS IndexFlatL2 / SQLite 与 FTS5） |
| engine/ports.py | astrbot/core/provider/provider.py 的批量嵌入方法及 astrbot/core/exceptions.py 的上传异常；其余为独立协议 |
| application/dashboard.py、visualization.py | astrbot/dashboard/services/knowledge_base_service.py、astrbot/dashboard/utils.py 的知识库方法 |
| application/multipart.py、upload.py | astrbot/dashboard/api/multipart.py、astrbot/core/utils/upload.py |
| ui/components/shared/KnowledgeBaseSelector.vue | dashboard/src/components/shared/KnowledgeBaseSelector.vue（接入插件列表、分页及错误重试） |
| ui/RetrievalTab.vue、i18n.js | dashboard/src/views/knowledge-base/components/RetrievalTab.vue 与中文知识库检索文案 |

主要改动：将框架导入改为相对导入，将数据目录和模型注入；Windows 中文数据路径通过 FAISS 字节序列与原子替换落盘；管理服务由 KiraAI 承载并跟踪任务生命周期；网页请求和翻译改用本插件入口；默认不更改候选归一化、融合权重（0.9）、返回分数或原文，`kb_dense_weight` 可调整稠密/稀疏权重。通用管理外壳不是 AstrBot Dashboard 全站的拷贝。目录中资料和供应商凭据不随插件分发。

1.0.0 进一步限制 URL 导入，只允许公开 HTTP(S) 地址并限制 Tavily 响应和正文大小；网页解析器只使用适配层传入的一把密钥。FTS5 回退使用限容的进程内 BM25 语料缓存，按有序库组合及文档事务变化失效，继续按原来的合并语料计算 IDF；同步修复后，回退只对与查询 token 有交集的块计分，并统一大小写与拉丁重音折叠，空查询不再扫描或建立缓存。正常 FTS5 路径不变。

验证边界：`tests/compare_upstream.py` 用同一离线模型比较真实上游与本插件，2026-12-26 对 fa2675413 运行通过，覆盖分块文本及默认权重下正常 FTS5 的检索/重排结果与分数。FTS5 不可用时的 BM25 回退、清洗严格化和 `kb_dense_weight` 非默认值仅由 Python 测试覆盖，未由该对比脚本覆盖；本轮同步未使用真实供应商或真实 API 做端到端测试。

同版导入补强：固定上游的[知识库上传入口](https://github.com/AstrBotDevs/AstrBot/blob/4362d7b42cd74a2a91bb8e4ddea541721dc829c2/astrbot/dashboard/server.py#L53-L126)允许 512 MiB 文件正文额度和 1 MiB 表单余量，并按声明的长度预检。插件保留这两项额度，同时核对实际接收字节与落盘的文件正文。JSON、解析/分块、在途名额和结束任务留存是插件新增边界，不声称与上游同值；具体见 [上传时的参数](<README.md#4-上传时的参数>)。限额内的资料仍沿用原分块和排序，不做截断。

发布或提供修改版网络服务时请按 AGPL 提供与运行版本相符的完整源码。安装 ZIP 是运行包，可从同一 [GitHub Release 的源码归档](https://github.com/BA7LCY/kira_plugin_knowledge_base/releases/tag/v1.0.0) 获得完整对应源码（含前端构建输入），无需接触私有部署记录。
