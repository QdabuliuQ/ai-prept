"""Agent Loop 主循环：预算、终止、finish 强制复检、降级交付。

这些测试用假的 LLM 与假的 Skill，验证**控制流**而非生成质量。
关键不变量：

1. ``finish`` 必走独立验收，模型说的不算；
2. 预算到顶 → 降级交付（partial），不是抛错；
3. 停滞 → 终止，不烧完预算；
4. 验收通过后直接导出 PPTX（不再交给流水线）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import config
import llm
from ppt_master.engines.agent.loop import AgentEngine
from ppt_master.engines.base import Budget, GenerateSpec, RunContext, SkillBridge

GOOD_PLAN = {
    "template_id": "星河智能产品发布会",
    "label_zh": "星河智能产品发布会",
    "palette": {
        "bg": "#0A0E14",
        "panel": "#141A22",
        "text": "#F2F5F8",
        "muted": "#8A96A3",
        "accent": "#4DA3FF",
        "accent2": "#FF7A45",
    },
    "slides": [
        {
            "file": "01_cover.svg",
            "role": "cover",
            "title": "发布会",
            "core_message": "开场",
            "geometry": "满版暗场，标题压左下",
            "visual_hook": "一道光带",
            "layout_regions": [
                {
                    "id": "title",
                    "role": "page-title",
                    "bounds": [72, 56, 1136, 96],
                    "padding": [12, 16, 12, 16],
                    "clearance": 12,
                },
                {
                    "id": "body",
                    "role": "body",
                    "bounds": [72, 176, 1136, 448],
                    "padding": [16, 16, 16, 16],
                    "clearance": 16,
                },
            ],
        },
        {
            "file": "02_content.svg",
            "role": "content",
            "title": "能力",
            "core_message": "三点能力",
            "geometry": "左右非对称双栏",
            "visual_hook": "超大数字",
            "layout_regions": [
                {
                    "id": "body",
                    "role": "body",
                    "bounds": [72, 176, 1136, 448],
                    "padding": [16, 16, 16, 16],
                    "clearance": 16,
                }
            ],
        },
        {
            "file": "03_ending.svg",
            "role": "ending",
            "title": "结束",
            "core_message": "收尾",
            "geometry": "横向路径",
            "visual_hook": "节点连线",
            "layout_regions": [
                {
                    "id": "body",
                    "role": "body",
                    "bounds": [72, 176, 1136, 448],
                    "padding": [16, 16, 16, 16],
                    "clearance": 16,
                }
            ],
        },
    ],
}


class FakeBridge(SkillBridge):
    """假 Skill：提供 catalog / style_card / ready / init_project / export。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.exports: list[Path] = []

    def ready(self) -> None:
        return None

    def init_project(self, name: str) -> Path:
        project = self.root / name
        project.mkdir(parents=True, exist_ok=True)
        return project

    def catalog(self) -> list[dict]:
        return [{"id": "dark-tech", "label_zh": "暗色科技"}]

    def style_card(self, style_id: str) -> str:
        return "## 暗色科技\n用色纪律：低饱和、单一强调色、大留白"

    def quality_report(self, project, *, file_name=None):
        return True, {"files": []}

    def export_argv(self, project, pptx_out, *, flags):
        return []

    def export_pptx(self, project, pptx_out, *, flags):
        path = Path(pptx_out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake-pptx")
        self.exports.append(path)
        return None


def _reply(name: str, args: dict[str, Any] | None = None) -> llm.ToolReply:
    call = llm.ToolCall(name=name, args=args or {})
    return llm.ToolReply(
        mode="pseudo",
        calls=[call],
        text="",
        assistant_message={"role": "assistant", "content": json.dumps({"action": {"name": name}})},
    )


class ScriptedLLM:
    """按脚本依次返回 reply；脚本用尽后重复最后一条。"""

    def __init__(self, replies: list[llm.ToolReply]) -> None:
        self.replies = list(replies)
        self.calls = 0

    def __call__(self, **kwargs: Any) -> llm.ToolReply:
        self.calls += 1
        idx = min(self.calls - 1, len(self.replies) - 1)
        return self.replies[idx]


@pytest.fixture(autouse=True)
def _stub_llm_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """不需要真实 key / 网络。"""
    monkeypatch.setattr(
        config,
        "llm_config",
        lambda: config.LlmConfig(api_keys=("test",), base_url="http://x", model="stub"),
    )
    monkeypatch.setattr(llm, "make_client_pool", lambda cfg: None)
    # 工作目录与产物根都落在 tmp
    import ppt_master.paths as paths

    monkeypatch.setattr(paths, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        AgentEngine, "_default_out_root", staticmethod(lambda: tmp_path / "agent-output")
    )


def _ctx(tmp_path: Path) -> RunContext:
    return RunContext(log=lambda s: None, bridge=FakeBridge(tmp_path))


def _stub_verdict(
    monkeypatch: pytest.MonkeyPatch, *, ok: bool = True, blocking: list[str] | None = None
) -> tuple[list[str], list[bool]]:
    """替换独立验收，返回 (calls, strict_flags) 供断言。"""
    from ppt_master.engines.agent import acceptance

    calls: list[str] = []
    strict_flags: list[bool] = []

    def fake_check(ws, prompt, bridge, *, strict=True):
        calls.append(prompt)
        strict_flags.append(strict)
        return acceptance.Verdict(ok=ok, blocking=list(blocking or []))

    monkeypatch.setattr(acceptance, "check_full_stage", fake_check)
    return calls, strict_flags


def _stub_export(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """替换 HTML 转包，记录是否被调用。"""
    import ppt_master.pipeline as pipeline

    captured: dict[str, Any] = {"convert_called": False}

    def fake_convert(pptx_path, *, template_id, out_root, **kwargs):
        captured["convert_called"] = True
        captured["pptx_path"] = pptx_path
        captured["template_id"] = template_id
        return Path(out_root) / template_id

    monkeypatch.setattr(pipeline, "_convert_to_html_slide", fake_convert)
    monkeypatch.setattr(pipeline, "_write_usage_into_template", lambda *a, **kw: None)
    return captured


def _spec(**over: Any) -> GenerateSpec:
    base = dict(
        prompt="AI 产品发布会", style="dark-tech", pages=3, template_id="abc123"
    )
    base.update(over)
    return GenerateSpec(**base)


# ---------------------------------------------------------------------------
# 正常路径：规划 → 独立验收 → 直接导出
# ---------------------------------------------------------------------------


def test_full_mode_accepts_and_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdict_calls, strict_flags = _stub_verdict(monkeypatch)
    exported = _stub_export(monkeypatch)
    scripted = ScriptedLLM(
        [
            _reply("read_style_card", {"style": "dark-tech"}),
            _reply("write_plan", {"plan": GOOD_PLAN}),
            _reply("finish", {"summary": "3 页完成"}),
        ]
    )
    monkeypatch.setattr(llm, "chat_tools", scripted)

    result = AgentEngine().run(_spec(), _ctx(tmp_path))

    assert result.ok is True
    assert result.engine == "agent"
    assert result.template_id == "abc123"
    assert result.quality_gate == "agent-verified"
    assert verdict_calls == ["AI 产品发布会"]
    assert strict_flags == [True], "agent 验收必须是 strict"
    assert exported["convert_called"] is True
    assert (tmp_path / "drafts" / "abc123.pptx").is_file()


def test_agent_result_tracks_steps_and_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_verdict(monkeypatch)
    _stub_export(monkeypatch)
    monkeypatch.setattr(
        llm,
        "chat_tools",
        ScriptedLLM(
            [
                _reply("write_plan", {"plan": GOOD_PLAN}),
                _reply("finish", {}),
            ]
        ),
    )
    result = AgentEngine().run(_spec(), _ctx(tmp_path))
    assert result.steps >= 1, "普通工具步计入 trace（finish 走独立验收不计）"
    assert result.llm_calls >= 2
    assert result.trace_path and Path(result.trace_path).is_file()


# ---------------------------------------------------------------------------
# finish 必须走独立验收
# ---------------------------------------------------------------------------


def test_finish_rejected_when_plan_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没写 plan 就 finish：真实验收必拒，最终降级而不是假装成功。"""
    monkeypatch.setattr(
        llm, "chat_tools", ScriptedLLM([_reply("finish", {"summary": "done"})])
    )
    result = AgentEngine().run(_spec(), _ctx(tmp_path))
    assert result.ok is False
    assert result.status == "partial"
    assert "finish" in (result.reason or "")


def test_finish_retries_then_degrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连续被拒达到上限后终止——不允许无限自我说服。"""
    verdict_calls, _ = _stub_verdict(monkeypatch, ok=False, blocking=["缺陷未修"])
    scripted = ScriptedLLM([_reply("finish", {})])
    monkeypatch.setattr(llm, "chat_tools", scripted)
    result = AgentEngine().run(_spec(), _ctx(tmp_path))
    assert result.status == "partial"
    assert len(verdict_calls) == 3, "最多复检 3 次"
    assert scripted.calls <= 4, f"应早停，实际调用 {scripted.calls} 次"


def test_rejected_finish_then_fix_then_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """被拒 → 按提示修 → 再 finish → 通过。这是正常修复回路。"""
    from ppt_master.engines.agent import acceptance

    verdicts = [
        acceptance.Verdict(ok=False, blocking=["样式闸门未过"]),
        acceptance.Verdict(ok=True),
    ]
    calls: list[int] = []

    def fake_check(ws, prompt, bridge, *, strict=True):
        calls.append(len(calls))
        return verdicts[min(len(calls) - 1, len(verdicts) - 1)]

    monkeypatch.setattr(acceptance, "check_full_stage", fake_check)
    _stub_export(monkeypatch)
    scripted = ScriptedLLM(
        [
            _reply("write_plan", {"plan": GOOD_PLAN}),  # 写入
            _reply("finish", {}),                        # 第一次被拒
            _reply("write_plan", {"plan": GOOD_PLAN}),   # 修正
            _reply("finish", {}),                        # 通过
        ]
    )
    monkeypatch.setattr(llm, "chat_tools", scripted)
    result = AgentEngine().run(_spec(budget=Budget(max_steps=10)), _ctx(tmp_path))
    assert result.ok is True
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# 预算与停滞：Harness 的止损
# ---------------------------------------------------------------------------


def test_budget_max_steps_degrades(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        llm, "chat_tools", ScriptedLLM([_reply("read_style_card", {"style": "dark-tech"})])
    )
    result = AgentEngine().run(_spec(budget=Budget(max_steps=3)), _ctx(tmp_path))
    assert result.status == "partial"
    assert "步数上限" in (result.reason or "")


def test_budget_max_llm_calls_degrades(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        llm, "chat_tools", ScriptedLLM([_reply("read_style_card", {"style": "dark-tech"})])
    )
    result = AgentEngine().run(
        _spec(budget=Budget(max_steps=100, max_llm_calls=2)), _ctx(tmp_path)
    )
    assert result.status == "partial"
    assert "调用数" in (result.reason or "")


def test_stall_detected_terminates_early(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """重复同样的失败动作 → 判定卡死，不烧完预算。"""
    scripted = ScriptedLLM([_reply("write_plan", {"plan": {"bogus": True}})])
    monkeypatch.setattr(llm, "chat_tools", scripted)
    result = AgentEngine().run(_spec(budget=Budget(max_steps=40)), _ctx(tmp_path))
    assert result.status == "partial"
    assert "卡死" in (result.reason or "")
    assert scripted.calls < 10, f"应早停，实际 {scripted.calls} 次"


# ---------------------------------------------------------------------------
# 前置校验：没有 Skill 就不启动
# ---------------------------------------------------------------------------


class UnreadyBridge(FakeBridge):
    def ready(self) -> None:
        from ppt_master.engines.base import EngineError

        raise EngineError("未找到 PPT Master Skill")


def test_missing_skill_refuses_to_start(tmp_path: Path) -> None:
    ctx = RunContext(log=lambda s: None, bridge=UnreadyBridge(tmp_path))
    result = AgentEngine().run(_spec(), ctx)
    assert result.ok is False
    assert result.status == "failed"
    assert "PPT Master" in (result.reason or "")


# ---------------------------------------------------------------------------
# 降级交付的产物：不整包作废
# ---------------------------------------------------------------------------


def test_degrade_keeps_workdir_and_trace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        llm, "chat_tools", ScriptedLLM([_reply("read_style_card", {"style": "dark-tech"})])
    )
    result = AgentEngine().run(_spec(budget=Budget(max_steps=2)), _ctx(tmp_path))
    assert result.status == "partial"
    workdir = Path(result.raw["agent_workdir"])
    assert workdir.is_dir()
    assert (workdir / ".agent" / "trace.jsonl").is_file()
    assert result.trace_path


def test_tool_error_does_not_kill_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """单次工具失败应回灌给模型，而不是终止整个循环。"""
    _stub_verdict(monkeypatch)
    _stub_export(monkeypatch)
    scripted = ScriptedLLM(
        [
            _reply("no_such_tool", {}),                  # 未知工具 → 错误回灌
            _reply("write_plan", {"plan": GOOD_PLAN}),
            _reply("finish", {}),
        ]
    )
    monkeypatch.setattr(llm, "chat_tools", scripted)
    result = AgentEngine().run(_spec(budget=Budget(max_steps=10)), _ctx(tmp_path))
    assert result.ok is True
    assert scripted.calls == 3


# ---------------------------------------------------------------------------
# package_only：只出 PPTX，不建 HTML 模板包
# ---------------------------------------------------------------------------


def test_package_only_skips_html_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """package_only=true 时验收通过后只导出 PPTX，不转 HTML 包。"""
    _stub_verdict(monkeypatch)
    exported = _stub_export(monkeypatch)
    monkeypatch.setattr(
        llm,
        "chat_tools",
        ScriptedLLM(
            [_reply("write_plan", {"plan": GOOD_PLAN}), _reply("finish", {})]
        ),
    )

    result = AgentEngine().run(_spec(package_only=True), _ctx(tmp_path))

    assert exported["convert_called"] is False
    assert result.ok is True
    assert result.raw.get("package_only") is True
    assert result.template_id is None
    assert (tmp_path / "drafts" / "abc123.pptx").is_file()


def test_html_pack_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """不传 package_only 时照样转 HTML 包。"""
    _stub_verdict(monkeypatch)
    exported = _stub_export(monkeypatch)
    monkeypatch.setattr(
        llm,
        "chat_tools",
        ScriptedLLM(
            [_reply("write_plan", {"plan": GOOD_PLAN}), _reply("finish", {})]
        ),
    )

    result = AgentEngine().run(_spec(), _ctx(tmp_path))

    assert exported["convert_called"] is True
    assert result.template_id == "abc123"
