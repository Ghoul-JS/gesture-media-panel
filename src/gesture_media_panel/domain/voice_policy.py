"""Fail-closed risk policy engine and deterministic confirmation state machine."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from gesture_media_panel.domain.voice_models import ActionPlan, ActionRisk
from gesture_media_panel.domain.web_catalog import is_valid_http_url

_RISK_SEVERITY: Mapping[ActionRisk, int] = MappingProxyType(
    {
        ActionRisk.SAFE: 0,
        ActionRisk.CONFIRM: 1,
        ActionRisk.BLOCKED: 2,
    }
)

TOOL_RISK_REGISTRY: Mapping[str, ActionRisk] = MappingProxyType(
    {
        # SAFE tools (execute immediately)
        "set_volume": ActionRisk.SAFE,
        "adjust_volume": ActionRisk.SAFE,
        "toggle_mute": ActionRisk.SAFE,
        "set_mute": ActionRisk.SAFE,
        "media_command": ActionRisk.SAFE,
        "play_media": ActionRisk.SAFE,
        "seek_relative": ActionRisk.SAFE,
        "open_app": ActionRisk.SAFE,
        "web_search": ActionRisk.SAFE,
        "window_action": ActionRisk.SAFE,
        "focus_window": ActionRisk.SAFE,
        "set_brightness": ActionRisk.SAFE,
        "dictate_text": ActionRisk.SAFE,
        "set_timer": ActionRisk.SAFE,
        "press_hotkey": ActionRisk.SAFE,
        "open_url": ActionRisk.SAFE,
        "open_folder": ActionRisk.SAFE,
        "take_screenshot": ActionRisk.SAFE,
        "system_info": ActionRisk.SAFE,
        "clipboard_read": ActionRisk.SAFE,
        "scroll_page": ActionRisk.SAFE,
        "run_macro": ActionRisk.SAFE,
        # CONFIRM tools (require explicit user confirmation before execution)
        "close_app": ActionRisk.CONFIRM,
        "system_power": ActionRisk.CONFIRM,
        "move_file": ActionRisk.CONFIRM,
        "rename_file": ActionRisk.CONFIRM,
        "run_approved_script": ActionRisk.CONFIRM,
        # BLOCKED tools (never executed)
        "raw_shell": ActionRisk.BLOCKED,
        "delete_file": ActionRisk.BLOCKED,
        "delete_recursive": ActionRisk.BLOCKED,
        "registry_edit": ActionRisk.BLOCKED,
        "download_execute": ActionRisk.BLOCKED,
    }
)

ConfirmationResolution = Literal["confirmed", "cancelled", "expired", "none"]


class RiskPolicyEngine:
    """Fail-closed policy evaluator with a clock-injected confirmation staging machine."""

    def __init__(self, registry: Mapping[str, ActionRisk] | None = None) -> None:
        self._registry: Mapping[str, ActionRisk] = (
            TOOL_RISK_REGISTRY if registry is None else MappingProxyType(dict(registry))
        )
        self._pending_plan: ActionPlan | None = None
        self._expires_at_ms: int | None = None

    def classify_tool(self, tool_name: str) -> ActionRisk:
        """Return canonical risk for tool_name; unknown tools fail closed to BLOCKED."""
        return self._registry.get(tool_name, ActionRisk.BLOCKED)

    def evaluate_plan(self, plan: ActionPlan) -> ActionRisk:
        """Return the highest risk across all calls, allowing spoken-only replies as SAFE."""
        if not plan.calls:
            if plan.spoken_response.strip():
                return ActionRisk.SAFE
            return ActionRisk.BLOCKED

        highest = ActionRisk.SAFE
        for call in plan.calls:
            canonical_risk = self.classify_tool(call.tool_name)
            if call.tool_name == "press_hotkey":
                normalized_keys = str(call.args.get("keys", "")).lower().replace(" ", "")
                if normalized_keys in {"ctrl+alt+del", "ctrl+alt+delete"}:
                    canonical_risk = ActionRisk.BLOCKED
                elif (
                    normalized_keys == "alt+f4"
                    and _RISK_SEVERITY[ActionRisk.CONFIRM] > _RISK_SEVERITY[canonical_risk]
                ):
                    canonical_risk = ActionRisk.CONFIRM
            elif call.tool_name == "open_url":
                raw_url = str(call.args.get("url", "")).strip()
                raw_browser = call.args.get("browser", "")
                browser_ok = raw_browser is None or (
                    isinstance(raw_browser, str)
                    and not any(ord(ch) < 32 for ch in raw_browser)
                )
                if not is_valid_http_url(raw_url) or not browser_ok:
                    canonical_risk = ActionRisk.BLOCKED
            effective_risk = (
                canonical_risk
                if _RISK_SEVERITY[canonical_risk] >= _RISK_SEVERITY[call.risk]
                else call.risk
            )
            if _RISK_SEVERITY[effective_risk] > _RISK_SEVERITY[highest]:
                highest = effective_risk
            if highest is ActionRisk.BLOCKED:
                return ActionRisk.BLOCKED

        return highest

    def stage_confirmation(self, plan: ActionPlan, *, now_ms: int, timeout_ms: int) -> None:
        """Stage a plan awaiting explicit user confirmation until now_ms + timeout_ms."""
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be > 0")
        self._pending_plan = plan
        self._expires_at_ms = now_ms + timeout_ms

    def get_pending(self, now_ms: int) -> ActionPlan | None:
        """Return the currently staged plan if still valid, auto-clearing if expired."""
        if self._pending_plan is None or self._expires_at_ms is None:
            return None
        if now_ms >= self._expires_at_ms:
            self.clear_pending()
            return None
        return self._pending_plan

    def resolve_confirmation(
        self,
        decision: Literal["confirm", "cancel"],
        *,
        now_ms: int,
    ) -> tuple[ConfirmationResolution, ActionPlan | None]:
        """Resolve a staged confirmation deterministically against now_ms."""
        if decision not in ("confirm", "cancel"):
            raise ValueError(f"decision must be 'confirm' or 'cancel', got {decision!r}")

        if self._pending_plan is None or self._expires_at_ms is None:
            return ("none", None)

        plan = self._pending_plan
        expires_at_ms = self._expires_at_ms
        self.clear_pending()

        if now_ms >= expires_at_ms:
            return ("expired", None)

        if decision == "confirm":
            return ("confirmed", plan)
        return ("cancelled", plan)

    def clear_pending(self) -> None:
        """Clear any staged confirmation plan."""
        self._pending_plan = None
        self._expires_at_ms = None
