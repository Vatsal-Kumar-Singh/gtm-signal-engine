"""Unit tests for dynamic OpenRouter free-model selection (mocked — no network)."""

from classifier import model_pool as mp


def test_param_size_extraction():
    assert mp._param_size("openai/gpt-oss-120b:free") == 120
    assert mp._param_size("google/gemma-4-31b-it:free") == 31
    assert mp._param_size("liquid/lfm-2.5-1.2b-instruct:free") == 1.2
    assert mp._param_size("x/no-size:free") == mp._UNTAGGED_RANK   # untagged -> neutral, not 0


def test_ranked_candidates_drops_unfit_variants():
    free = ["x/foo-thinking:free", "x/gpt-120b:free", "x/qwen3-coder:free",
            "y/model-vl:free", "z/big-70b:free", "w/guard-8b:free"]
    r = mp._ranked_candidates(free)
    for bad in ("x/foo-thinking:free", "x/qwen3-coder:free", "y/model-vl:free", "w/guard-8b:free"):
        assert bad not in r
    assert r[0] == "x/gpt-120b:free"        # biggest first (120 > 70)


def test_select_maximizes_provider_diversity(monkeypatch):
    monkeypatch.setattr(mp, "_free_models",
                        lambda k: ["a/m1-70b:free", "a/m2-30b:free", "b/m3-100b:free", "c/m4-20b:free"])
    monkeypatch.setattr(mp, "_probe", lambda m, k, p: True)   # all healthy
    sel = mp.select(3, "key", use_cache=False)
    assert len(sel) == 3
    assert len({mp._provider(m) for m in sel}) == 3        # one per provider, not two from "a"


def test_select_skips_unhealthy(monkeypatch):
    monkeypatch.setattr(mp, "_free_models", lambda k: ["a/up-70b:free", "b/down-90b:free", "c/up-30b:free"])
    monkeypatch.setattr(mp, "_probe", lambda m, k, p: "down" not in m)
    sel = mp.select(3, "key", use_cache=False)
    assert sel == ["a/up-70b:free", "c/up-30b:free"]       # the dead one is dropped, no crash


def test_resolve_expands_auto_slots(monkeypatch):
    monkeypatch.setattr(mp, "select", lambda n, k, exclude=(), use_cache=True: ["x/aa:free", "y/bb:free"][:n])
    assert mp.resolve(("gemini", "auto:2"), "key") == ["gemini", "x/aa:free", "y/bb:free"]
    assert mp.resolve(("gemini", "openai/gpt-oss-120b:free"), "key") == ["gemini", "openai/gpt-oss-120b:free"]


def test_no_key_or_zero_returns_empty():
    assert mp.select(3, "") == []
    assert mp.select(0, "key") == []


def test_resolve_drops_auto_zero_token():
    # An auto:0 / unfillable slot must NEVER leak to the API as a model id (verification HIGH #1).
    assert mp.resolve(("gemini", "auto:0"), "key") == ["gemini"]
    assert mp.resolve(("auto:0",), "key") == []


def test_slot_k_parsing():
    assert mp._slot_k("auto") == 1
    assert mp._slot_k("auto:2") == 2
    assert mp._slot_k("auto:0") == 0
    assert mp._slot_k("auto:-3") == 0          # negative -> dropped, not coerced to 1
    assert mp._slot_k("auto:x") == 1           # typo -> ask for 1, never crash


def test_is_fit_excludes_nemotron_keeps_generalists():
    assert mp._is_fit("nvidia/llama-3.1-nemotron-ultra-253b-v1:free") is False  # reasoning-wrapper
    assert mp._is_fit("x/foo-reasoning:free") is False
    assert mp._is_fit("x/envision-chat-70b:free") is True   # 'vision' substring no longer over-drops
    assert mp._is_fit("x/imagen-text-12b:free") is True
    assert mp._is_fit("openai/gpt-oss-120b:free") is True


def test_param_size_untagged_gets_neutral_rank():
    assert mp._param_size("deepseek/deepseek-chat-v3-0324:free") == mp._UNTAGGED_RANK
    assert mp._param_size("openai/gpt-oss-120b:free") == 120
    assert mp._param_size("meta-llama/llama-3.3-70b-instruct:free") == 70


def test_disk_cache_rejects_subquorum_and_bad_shape(tmp_path, monkeypatch):
    import json as _json
    p = tmp_path / "pool.json"
    monkeypatch.setattr(mp, "_CACHE_PATH", p)
    # too-small cached selection for n=2 -> treated as a miss (not pinned)
    p.write_text(_json.dumps({"2|": {"models": ["a/x:free"], "ts": mp.time.time()}}), encoding="utf-8")
    assert mp._load_disk_cache("2|", 2) is None
    assert mp._load_disk_cache("2|", 1) == ["a/x:free"]
    # wrong-shape file -> None, no crash
    p.write_text("[]", encoding="utf-8")
    assert mp._load_disk_cache("2|", 1) is None
