"""A profile is hand-edited, so mistakes must be caught with a message that says what to fix."""

import copy

import pytest
import yaml

from classifier import config
from classifier.config import Config, ProfileError, load_profile


def _write(tmp_path, data):
    path = tmp_path / "p.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_typo_in_a_section_name_is_rejected(tmp_path, example_profile):
    bad = copy.deepcopy(example_profile)
    bad["icp"]["persona"]["strong_keyword"] = bad["icp"]["persona"].pop("strong_keywords")
    with pytest.raises(ProfileError, match="icp.persona"):
        load_profile(_write(tmp_path, bad))


def test_unknown_top_level_section_is_rejected(tmp_path, example_profile):
    with pytest.raises(ProfileError, match="rooting"):
        load_profile(_write(tmp_path, {**example_profile, "rooting": {}}))


def test_reversed_size_limits_are_rejected(tmp_path, example_profile):
    bad = copy.deepcopy(example_profile)
    bad["icp"]["min_employees"] = 9000
    with pytest.raises(ProfileError, match="min_employees"):
        load_profile(_write(tmp_path, bad))


def test_missing_file_and_bad_yaml_are_profile_errors(tmp_path):
    with pytest.raises(ProfileError, match="cannot read"):
        load_profile(tmp_path / "nope.yaml")
    broken = tmp_path / "b.yaml"
    broken.write_text("name: [", encoding="utf-8")
    with pytest.raises(ProfileError, match="not valid YAML"):
        load_profile(broken)


def test_unknown_judge_mode_is_an_error_not_a_silent_default(monkeypatch):
    monkeypatch.setenv("JUDGE_MODE", "gemnii")
    with pytest.raises(ProfileError, match="gemnii"):
        Config.from_env()


def test_prompt_is_filled_from_the_profile():
    prompt = config.classify_prompt()
    assert "Example Automation" in prompt and "revenue operations" in prompt
    assert "{seller" not in prompt and "{judge_notes}" not in prompt and "{title}" in prompt
