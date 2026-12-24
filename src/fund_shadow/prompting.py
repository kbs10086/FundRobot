from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, Mapping

from pydantic import BaseModel


_ROLE_FILES = {
    "research_director": "01_research_director.system.md",
    "data_researcher": "02_data_researcher.system.md",
    "portfolio_researcher_1": "03_portfolio_researcher_1.system.md",
    "portfolio_researcher_2": "04_portfolio_researcher_2.system.md",
    "portfolio_researcher_3": "05_portfolio_researcher_3.system.md",
    "risk_researcher": "06_risk_researcher.system.md",
    "report_editor": "07_report_editor.system.md",
    "quant_research_researcher": "09_quant_research_researcher.system.md",
}
_SKILL_FILES_BY_AGENT = {
    "quant_research_researcher": (
        "stock-selection/SKILL.md",
    ),
}


def prompt_json(value: Any) -> str:
    def serialize(item: Any) -> Any:
        if isinstance(item, BaseModel):
            return item.model_dump(mode="json")
        if isinstance(item, (date, datetime)):
            return item.isoformat()
        raise TypeError(f"提示词包含不可序列化类型: {type(item).__name__}")

    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=serialize)


class PromptRepository:
    def __init__(self, root: str | Path = Path("prompts/mvp")):
        self.root = Path(root)
        self.skill_root = Path(root).resolve().parent.parent / "skills"
        self._shared = (self.root / "00_shared_contract.md").read_text(encoding="utf-8").strip()
        self._role_prompts = {
            agent: (self.root / filename).read_text(encoding="utf-8").strip()
            for agent, filename in _ROLE_FILES.items()
        }
        self._skill_prompts: dict[str, str] = {}
        for agent, filenames in _SKILL_FILES_BY_AGENT.items():
            blocks: list[str] = []
            paths = [self.skill_root / filename for filename in filenames]
            # factor 子文件夹中新增的技能自动加入量化研究角色的系统提示，
            # 避免技能文件变化后仍引用旧文件名。
            paths.extend(sorted((self.skill_root / "factor").glob("*.md")))
            for path in paths:
                if path.exists():
                    blocks.append(
                        f"### Skill: {path.relative_to(self.skill_root).as_posix()}\n\n"
                        + path.read_text(encoding="utf-8").strip()
                    )
            if blocks:
                self._skill_prompts[agent] = (
                    "\n\n# 本角色的技能库\n\n"
                    "以下技能是方法规范，不是数据来源；所有结论仍以本轮注入的"
                    "数据、工具结果和审计契约为准。\n\n"
                    + "\n\n".join(blocks)
                )

    def system_prompt(self, agent: str) -> str:
        try:
            role_prompt = self._role_prompts[agent]
        except KeyError as exc:
            raise KeyError(f"未配置角色提示词: {agent}") from exc
        skill_prompt = self._skill_prompts.get(agent, "")
        return f"{self._shared}\n\n{role_prompt}{skill_prompt}"

    def user_prompt(
        self,
        *,
        run_id: str,
        as_of: str,
        task_mode: str,
        data_snapshot_id: str | None,
        sections: Mapping[str, Any],
        instruction: str,
    ) -> str:
        context = (
            "<RUN_CONTEXT>\n"
            f"run_id: {run_id}\n"
            f"as_of: {as_of}\n"
            f"task_mode: {task_mode}\n"
            f"data_snapshot_id: {data_snapshot_id or ''}\n"
            "locale: zh-CN\n"
            "prompt_version: 2.0.0\n"
            "</RUN_CONTEXT>"
        )
        blocks = [context]
        for tag, value in sections.items():
            normalized_tag = tag.strip().upper()
            blocks.append(f"<{normalized_tag}>\n{prompt_json(value)}\n</{normalized_tag}>")
        blocks.append(instruction.strip())
        return "\n\n".join(blocks)
