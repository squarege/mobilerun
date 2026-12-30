"""Opt-in broker inspection actions and recovery rules."""

from mobilerun.capabilities.broker_inspection import actions, recovery
from mobilerun.macro.action_spec import ActionSpec


def _label(action):
    return str(action.get("label") or action.get("phase") or "")


ACTIONS = {
    "ensure_broker_session": ActionSpec(
        actions.ensure_broker_session,
        required_fields=("broker_name",),
        recovery_fields=("broker_name",),
        establishes_context=True,
        verify_completion=recovery.verify_session,
        record_completion=recovery.record_session,
        describe=lambda action: str(action.get("broker_name") or ""),
    ),
    "verify_money_sum": ActionSpec(
        actions.verify_money_sum,
        recovery_fields=None,
        readiness_error=actions.money_input_error,
        describe=_label,
    ),
    "verify_order_status": ActionSpec(
        actions.verify_order_status,
        required_fields=("status_texts",),
        recovery_fields=None,
        describe=_label,
    ),
    "verify_order_funds": ActionSpec(
        actions.verify_order_funds,
        required_fields=("quantity", "expect_text"),
        # The step reads whichever dialog appears; its pre_state is the form recovery must return to.
        establishes_context=True,
        readiness_error=actions.lowered_order_error,
        verify_completion=lambda *_: (False, "必须由 Macro 重新下单"),
        recovery_tools=("close_funds_popup", "set_order_quantity"),
        describe=_label,
    ),
    "close_funds_popup": ActionSpec(
        actions.close_funds_popup,
        recovery_fields=(),
        readiness_error=actions.close_funds_popup_error,
    ),
    "set_order_quantity": ActionSpec(
        actions.set_order_quantity,
        required_fields=("quantity",),
        recovery_fields=("quantity",),
        readiness_error=actions.set_order_quantity_error,
        describe=lambda action: str(action.get("quantity") or ""),
    ),
    "cancel_active_order": ActionSpec(
        actions.cancel_active_order,
        required_fields=("history_header_text",),
        high_risk=True,
        describe=_label,
    ),
    "dismiss_new_share_popup": ActionSpec(
        actions.dismiss_new_share_popup,
        # Safe, idempotent overlay handling: let recovery invoke it directly.
        recovery_fields=(),
        describe=lambda action: str(
            action.get("label") or action.get("intent") or "关闭新股批量申购弹窗"
        ),
    ),
}

RECOVERY_RULES = recovery.RECOVERY_RULES

PARAMETER_HINTS: dict[str, dict[str, str]] = {
    "broker_name": {
        "label": "券商名称",
        "description": "登录页要匹配的券商卡片名称",
    },
    "password_secret_id": {
        "label": "交易密码凭证",
        "description": "本地凭证库中的密码引用 ID，仅服务端解析",
    },
    "stock_code": {
        "label": "证券代码",
        "description": "下单页输入的 6 位股票或 ETF 代码",
    },
    "quantity": {
        "label": "委托数量",
        "description": "买入下单股数（通常为 100 股整数倍）",
    },
    "pending_statuses": {
        "label": "在途委托状态",
        "description": "下单后视为有效的状态文案，多项用 | 分隔，支持 前缀(*) 通配",
    },
    "target_texts": {
        "label": "委托核验目标",
        "description": "在委托列表中定位本次标的行的匹配文案，多项用 | 分隔",
    },
    "history_header_text": {
        "label": "历史区标题",
        "description": "撤单页分隔当前与历史委托的标题，仅撤其上方记录",
    },
    "active_cancel_texts": {
        "label": "可撤单按钮文案",
        "description": "允许点击的撤单文案白名单，多项用 | 分隔（如 撤买|全撤）",
    },
    "cancel_target_text": {
        "label": "优先撤单文案",
        "description": "存在多种撤单按钮时优先精确匹配的文本",
    },
    "cancelled_statuses": {
        "label": "已撤单状态",
        "description": "撤单后视为成功的终态文案，多项用 | 分隔，支持 前缀(*) 通配",
    },
}
