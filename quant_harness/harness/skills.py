"""Trusted, versioned research skills (not permission grants)."""

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class Skill:
    name: str
    version: str
    instructions: str

    def __post_init__(self) -> None:
        if not all(isinstance(s, str) and s.strip() for s in
                   (self.name, self.version, self.instructions)):
            raise ValueError("skill name, version and instructions are required")
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", self.name) or len(self.name) > 64:
            raise ValueError("skill name must be a safe lowercase identifier")


class SkillRegistry:
    def __init__(self) -> None:
        self._skills: dict[str, Skill] = {}

    def register(self, skill: Skill) -> None:
        if skill.name in self._skills:
            raise ValueError("duplicate skill")
        self._skills[skill.name] = skill

    def get(self, name: str) -> Skill:
        return self._skills[name]


def default_skills() -> SkillRegistry:
    registry = SkillRegistry()
    registry.register(Skill(
        "price-study", "1.0.0",
        "Describe the immutable synthetic price snapshot using the provided "
        "research tool when necessary. Explain sample limitations. "
        "Do not infer a profitable trading strategy or place orders.",
    ))
    registry.register(Skill(
        "backtest-study", "1.0.0",
        "Evaluate only the host-authorized historical snapshot and fixed strategy. "
        "Report realized historical simulation metrics with costs, sizing and open-position "
        "limitations; do not treat them as forecasts, recommend real trades or invent results.",
    ))
    registry.register(Skill(
        "walk-forward-study", "1.0.0",
        "Formulate research hypotheses and critique the fixed host-approved candidate set. "
        "Request the study tool only when necessary. Distinguish training from unseen folds; "
        "report all gate failures and stress limitations. A passed research gate is not "
        "strategy release approval. Never change criteria after seeing results, invent results "
        "or trade. Delegate qualitative critique only to text-only research subagents.",
    ))
    return registry
