"""将求解结果转换为只读时间段，不执行排程写入指令。"""

from app.services.schedule_action_plan import build_schedule_plan


def build_preview_result(context: dict) -> dict:
    plan = build_schedule_plan(
        **{key: context[key] for key in (
            "tasks", "instruments", "solver", "task_starts", "task_ends",
            "presences", "split_unit_presences", "horizon_start", "working_context",
        )},
        schedule_run_id="preview",
        supersedes=(), notify=None, calendar_snapshot=None, base_epoch=0,
        frozen_boundary=context["now"], confirmed_boundary=context["now"],
        # 预览需要返回未签批任务，但不执行这份计划。
        forecast_task_ids=set(), preserved_status_task_ids=set(),
        immovable_statuses=set(), preserved_statuses=set(),
    )
    return {
        "status": "ok",
        "slots": plan.slots,
        "instrument_bridges": tuple(
            {
                "task_id": bridge["task_id"],
                "instrument_id": bridge["instrument_id"],
            }
            for bridge in context["instrument_bridges"]
            if context["solver"].Value(bridge["presence"])
        ),
    }
