"""The broker app's bottom trade tab is not usable during cold startup."""

from mobilerun.capabilities.broker_inspection.recovery import TARGET_PACKAGE
from mobilerun.macro.action_spec import TapReadiness


def _startup_overlay_visible(state):
    for node in state.get("nodes", []):
        labels = [str(node.get(key) or "") for key in ("text", "content_description")]
        if any(
            label.startswith(("加载中", "正在加载", "正在初始化", "请求失败"))
            or label == "pop页面属性"
            for label in labels
        ) or "pop-layer" in str(node.get("resource_id") or ""):
            return True
    return False


TRADE_TAB_READINESS = TapReadiness(
    package=TARGET_PACKAGE,
    selector={"resource_id": f"{TARGET_PACKAGE}:id/title", "text": "交易"},
    screen_blocked=_startup_overlay_visible,
)
