import pytest
from ..application.chat_settings import chat_settings_patch, effective_chat_settings, read_chat_settings


def test_independent_overrides_and_restore():
    rules = {"only_count": {"kb_final_top_k": 3}, "only_names": {"kb_names": ["手册"]},
             "both": {"kb_names": ["B"], "kb_final_top_k": 9}, "off": [], "empty": {},
             "restore_names": {"kb_names": None, "kb_final_top_k": 1},
             "restore_count": {"kb_names": [], "kb_final_top_k": None}}
    cfg = {"chat_libraries": "A", **chat_settings_patch({"session_libraries": rules})}
    assert "empty" not in read_chat_settings(cfg)["session_libraries"]
    cfg.update(chat_libraries="新默认", kb_final_top_k=8, kb_fusion_top_k=31, kb_dense_weight=0.3, chat_mode="agent")
    for sid, names, count in [("only_count", ["新默认"], 3), ("only_names", ["手册"], 8),
                              ("both", ["B"], 9), ("off", [], 8), ("empty", ["新默认"], 8),
                              ("restore_names", ["新默认"], 1), ("restore_count", [], 8)]:
        effective = effective_chat_settings(cfg, sid)
        assert (effective["chat_libraries"], effective["kb_final_top_k"]) == (names, count)
        assert (effective["kb_fusion_top_k"], effective["kb_dense_weight"], effective["chat_mode"]) == (31, 0.3, "agent")


def test_dense_weight_bounds_and_defaults():
    for bad in (-0.1, 1.1, True, "0.5", float("nan"), float("inf")):
        with pytest.raises(ValueError, match="稠密权重"):
            chat_settings_patch({"kb_dense_weight": bad})
    assert chat_settings_patch({"kb_dense_weight": 0}) == {"kb_dense_weight": 0.0}
    assert chat_settings_patch({"kb_dense_weight": 1}) == {"kb_dense_weight": 1.0}
    assert read_chat_settings({"kb_dense_weight": 0.25})["kb_dense_weight"] == 0.25
    assert read_chat_settings({"kb_dense_weight": 1.5})["kb_dense_weight"] == 0.9
    assert read_chat_settings({})["kb_dense_weight"] == 0.9


@pytest.mark.parametrize("bad", [{"kb_final_top_k": v} for v in (0,1001,1.5,True,"3")] +
                         [{"kb_names": "手册"},{"kb_names": [3]}, {"kb_fusion_top_k": 10}, {"chat_mode": "agent"}])
def test_invalid_override_does_not_open_any_library(bad):
    cfg = {"chat_libraries": "default", "session_libraries": {"x": bad}}
    with pytest.raises(ValueError):
        chat_settings_patch({"session_libraries": cfg["session_libraries"]})
    assert effective_chat_settings(cfg,"x")["chat_libraries"] == []
