"""聊天检索配置：读取旧版格式，网页使用数组、对象和数值。"""
import json
import math

LIMITS = {"kb_fusion_top_k": 20, "kb_final_top_k": 5}
DENSE_WEIGHT = "kb_dense_weight"
DENSE_WEIGHT_DEFAULT = 0.9


def _dense_weight(value):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not 0 <= value <= 1
    ):
        raise ValueError("稠密权重必须是 0 到 1 之间的数值，原设置未改变。")
    return float(value)


def _names(value):
    if not isinstance(value, list) or not all(isinstance(n, str) and n.strip() for n in value):
        raise ValueError("请从列表里选择知识库。")
    return list(dict.fromkeys(value))


def _overrides(value):
    if isinstance(value, str):  # 0.1.3 的会话规则是 JSON 字符串
        value = json.loads(value or "{}")
    if not isinstance(value, dict) or any(not isinstance(k, str) or not k.strip() for k in value):
        raise ValueError("请选择有效的会话。")
    rules = {}
    for sid, rule in value.items():
        if isinstance(rule, list):  # 旧版列表始终是显式覆盖，包括禁用用的 []。
            rule = {"kb_names": rule}
        if not isinstance(rule, dict) or set(rule) - {"kb_names", "kb_final_top_k"}:
            raise ValueError("会话只能单独指定知识库和最终返回条数。")
        overrides = {}
        if rule.get("kb_names") is not None:
            overrides["kb_names"] = _names(rule["kb_names"])
        if rule.get("kb_final_top_k") is not None:
            n = rule["kb_final_top_k"]
            if type(n) is not int or not 1 <= n <= 1000:
                raise ValueError("会话最终返回条数必须是 1 到 1000 的整数。")
            overrides["kb_final_top_k"] = n
        if overrides:
            rules[sid] = overrides
    return rules


def read_chat_settings(cfg):
    libraries = cfg.get("chat_libraries", [])
    if isinstance(libraries, str):
        libraries = [n.strip() for n in libraries.split(",") if n.strip()]
    try:
        names = _names(libraries)
    except ValueError:
        names = []
    try:
        overrides = _overrides(cfg.get("session_libraries", {}))
        invalid = False
    except ValueError:
        overrides, invalid = {}, True  # 旧权限读不出来时不退回到默认库。
    values = {"chat_libraries": names, "chat_mode": "agent" if cfg.get("chat_mode") == "agent" else "normal",
              "session_libraries": overrides, "session_rules_invalid": invalid}
    for key, default in LIMITS.items():
        n = cfg.get(key)
        values[key] = n if type(n) is int and 1 <= n <= 1000 else default
    try:
        values[DENSE_WEIGHT] = _dense_weight(cfg.get(DENSE_WEIGHT))
    except ValueError:
        values[DENSE_WEIGHT] = DENSE_WEIGHT_DEFAULT
    return values


def effective_chat_settings(cfg, sid):
    """每个字段独立继承；有旧规则读不出来时仍禁止查库。"""
    settings = read_chat_settings(cfg)
    rule = settings["session_libraries"].get(str(sid), {})
    settings["chat_libraries"] = [] if settings["session_rules_invalid"] else rule.get("kb_names", settings["chat_libraries"])
    settings["kb_final_top_k"] = rule.get("kb_final_top_k", settings["kb_final_top_k"])
    return settings


def chat_settings_patch(data):
    unknown = set(data) - {"chat_libraries", "chat_mode", "session_libraries", DENSE_WEIGHT, *LIMITS}
    if unknown or not data:
        raise ValueError("请只保存已修改的知识库设置。")
    patch = dict(data)
    if "chat_libraries" in patch:
        names = _names(patch["chat_libraries"])
        # 仍兼容旧版的普通库名，同时无损存储含英文逗号的库名。
        patch["chat_libraries"] = names if any("," in n or n.strip() != n for n in names) else ",".join(names)
    if "chat_mode" in patch and patch["chat_mode"] not in ("normal", "agent"):
        raise ValueError("请选择有效的聊天检索方式。")
    if "session_libraries" in patch:
        patch["session_libraries"] = json.dumps(_overrides(patch["session_libraries"]), ensure_ascii=False)
    for key in LIMITS.keys() & patch.keys():
        if type(patch[key]) is not int or not 1 <= patch[key] <= 1000:
            raise ValueError("结果数必须是 1 到 1000 的整数，原设置未改变。")
    if DENSE_WEIGHT in patch:
        patch[DENSE_WEIGHT] = _dense_weight(patch[DENSE_WEIGHT])
    return patch
