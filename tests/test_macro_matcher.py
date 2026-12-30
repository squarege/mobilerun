from mobilerun.macro.matcher import compare_states


def test_phone_only_guard_allows_volatile_ui_tree():
    result = compare_states(
        {"phone_state": {"package": "com.example"}},
        {"phone_state": {"package": "com.example"}, "nodes": [{"text": "dynamic"}]},
    )
    assert result.matches


def test_expected_package_does_not_match_missing_observed_package():
    result = compare_states(
        {"phone_state": {"package": "com.hexin.plat.android"}},
        {"phone_state": {"package": None}, "nodes": []},
    )
    assert not result.matches
    assert "package mismatch" in result.reason

    missing = compare_states(
        {"phone_state": {"package": "com.hexin.plat.android"}},
        {"phone_state": {}, "nodes": []},
    )
    assert not missing.matches
    assert "package mismatch" in missing.reason
